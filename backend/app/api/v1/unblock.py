"""API: заявки на разблокировку (`/unblock-requests`).

Доступ — оператор и выше. Решения (approve / reject) пишутся в audit, при
approve мут реально снимается через `release_mute_core` + Redis-чистка.
Уведомление в личку — best-effort через `bot_messenger`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

import structlog
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.v1.deps import OperatorDep, SessionDep, TenantDep
from app.config import settings
from app.db.models.core import Bot, Chat
from app.db.models.moderation import MuteState, UnblockRequest, Violation
from app.services.audit_service import write_audit
from app.services.bot_messenger import send_bot_text
from app.services.unblock_service import release_mute_core, release_mute_redis

log = structlog.get_logger()

router = APIRouter(prefix="/unblock-requests", tags=["unblock"])


# ── DTO ──────────────────────────────────────────────────────────────────


class UnblockRequestOut(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    mute_state_id: uuid.UUID
    external_user_id: int
    external_chat_id_dm: int
    requester_name: str | None
    requester_username: str | None
    message_text: str | None
    status: str
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None
    decision_note: str | None
    created_at: datetime
    # Расширенный контекст для UI:
    chat_id: uuid.UUID | None = None
    chat_title: str | None = None
    external_chat_id: int | None = None
    level: int | None = None
    mute_until: datetime | None = None
    last_violation_matched: list[str] | None = None
    last_violation_message: str | None = None

    model_config = {"from_attributes": True}


class DecisionPayload(BaseModel):
    note: str | None = Field(None, max_length=1000)


# ── helpers ──────────────────────────────────────────────────────────────


async def _enrich(session, req: UnblockRequest) -> UnblockRequestOut:
    """Достаёт контекст к заявке: чат, mute, последнее нарушение пользователя."""
    out = UnblockRequestOut.model_validate(req)

    mute = (await session.execute(
        select(MuteState).where(MuteState.id == req.mute_state_id)
    )).scalar_one_or_none()
    if mute is not None:
        out.chat_id = mute.chat_id
        out.level = mute.level
        out.mute_until = mute.mute_until
        chat = (await session.execute(
            select(Chat).where(Chat.id == mute.chat_id)
        )).scalar_one_or_none()
        if chat is not None:
            out.chat_title = chat.title
            out.external_chat_id = chat.external_chat_id

        # Последнее нарушение того же пользователя в том же чате
        v = (await session.execute(
            select(Violation)
            .where(
                Violation.chat_id == mute.chat_id,
                Violation.external_user_id == req.external_user_id,
            )
            .order_by(Violation.ts.desc())
            .limit(1)
        )).scalar_one_or_none()
        if v is not None:
            out.last_violation_matched = list(v.matched or [])
            out.last_violation_message = v.message_text
    return out


# ── GET / ────────────────────────────────────────────────────────────────


@router.get("", response_model=list[UnblockRequestOut])
async def list_unblock_requests(
    _: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    status_filter: Literal["pending", "approved", "rejected", "all"] = Query("pending", alias="status"),
    limit: int = Query(100, ge=1, le=500),
):
    q = select(UnblockRequest).where(UnblockRequest.tenant_id == tenant.id)
    if status_filter != "all":
        q = q.where(UnblockRequest.status == status_filter)
    q = q.order_by(UnblockRequest.created_at.desc()).limit(limit)
    rows = (await session.execute(q)).scalars().all()

    out: list[UnblockRequestOut] = []
    for r in rows:
        out.append(await _enrich(session, r))
    return out


# ── POST {id}/approve ────────────────────────────────────────────────────


@router.post("/{request_id}/approve", response_model=UnblockRequestOut)
async def approve_unblock_request(
    request_id: uuid.UUID,
    payload: DecisionPayload,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    req = (await session.execute(
        select(UnblockRequest).where(
            UnblockRequest.id == request_id,
            UnblockRequest.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if req is None:
        raise HTTPException(status_code=404, detail="Unblock request not found")
    if req.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Заявка уже в статусе '{req.status}', решение не изменить",
        )

    mute = (await session.execute(
        select(MuteState).where(MuteState.id == req.mute_state_id)
    )).scalar_one_or_none()
    if mute is None:
        raise HTTPException(status_code=410, detail="Связанный mute не найден (был удалён)")

    chat = (await session.execute(
        select(Chat).where(Chat.id == mute.chat_id)
    )).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=410, detail="Связанный чат не найден")

    # 1) Снять мут (через core — единая точка)
    await release_mute_core(
        session,
        mute=mute,
        actor_user_id=actor.user_id,
        reason=f"Approve unblock request {req.id}" + (f": {payload.note}" if payload.note else ""),
        action_label="mute.release",
        audit_payload_extra={
            "via": "unblock_request",
            "unblock_request_id": str(req.id),
            "external_chat_id": chat.external_chat_id,
        },
    )

    # 2) Обновить заявку
    now = datetime.utcnow().replace(tzinfo=req.created_at.tzinfo)  # tz-aware
    req.status = "approved"
    req.decided_by_user_id = actor.user_id
    req.decided_at = now
    req.decision_note = payload.note

    # 3) Audit для самой заявки
    await write_audit(
        session,
        tenant_id=tenant.id,
        actor_user_id=actor.user_id,
        action="unblock.approve",
        target_type="unblock_request",
        target_id=str(req.id),
        payload={
            "external_user_id": req.external_user_id,
            "chat_id": str(chat.id),
            "external_chat_id": chat.external_chat_id,
            "note": payload.note,
        },
    )
    await session.commit()
    await session.refresh(req)
    log.info(
        "unblock.approved",
        request_id=str(req.id),
        actor=str(actor.user_id) if actor.user_id else "admin_token",
    )

    # 4) Redis-чистка soft-mute
    await release_mute_redis(
        settings.redis_url,
        external_chat_id=chat.external_chat_id,
        external_user_id=req.external_user_id,
    )

    # 5) Уведомление пользователю в личку (best-effort)
    bot = (await session.execute(
        select(Bot).where(Bot.tenant_id == tenant.id).limit(1)
    )).scalar_one_or_none()
    if bot is not None:
        title = chat.title or f"чат #{chat.external_chat_id}"
        text = (
            f"✅ Ваша заявка одобрена. Блокировка в чате «{title}» снята.\n"
            f"Пожалуйста, соблюдайте правила чата."
        )
        if payload.note:
            text += f"\n\nКомментарий администратора: {payload.note}"
        await send_bot_text(
            session,
            bot_id=bot.id,
            chat_id_ext=req.external_chat_id_dm,
            text=text,
            log_kind="unblock_approve",
        )

    return await _enrich(session, req)


# ── POST {id}/reject ─────────────────────────────────────────────────────


@router.post("/{request_id}/reject", response_model=UnblockRequestOut)
async def reject_unblock_request(
    request_id: uuid.UUID,
    payload: DecisionPayload,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    req = (await session.execute(
        select(UnblockRequest).where(
            UnblockRequest.id == request_id,
            UnblockRequest.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if req is None:
        raise HTTPException(status_code=404, detail="Unblock request not found")
    if req.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Заявка уже в статусе '{req.status}', решение не изменить",
        )

    now = datetime.utcnow().replace(tzinfo=req.created_at.tzinfo)
    req.status = "rejected"
    req.decided_by_user_id = actor.user_id
    req.decided_at = now
    req.decision_note = payload.note

    # Достанем чат — для подстановки названия в уведомлении пользователю
    mute = (await session.execute(
        select(MuteState).where(MuteState.id == req.mute_state_id)
    )).scalar_one_or_none()
    chat = None
    if mute is not None:
        chat = (await session.execute(
            select(Chat).where(Chat.id == mute.chat_id)
        )).scalar_one_or_none()

    await write_audit(
        session,
        tenant_id=tenant.id,
        actor_user_id=actor.user_id,
        action="unblock.reject",
        target_type="unblock_request",
        target_id=str(req.id),
        payload={
            "external_user_id": req.external_user_id,
            "chat_id": str(chat.id) if chat else None,
            "external_chat_id": chat.external_chat_id if chat else None,
            "note": payload.note,
        },
    )
    await session.commit()
    await session.refresh(req)
    log.info(
        "unblock.rejected",
        request_id=str(req.id),
        actor=str(actor.user_id) if actor.user_id else "admin_token",
    )

    # Уведомление в личку
    bot = (await session.execute(
        select(Bot).where(Bot.tenant_id == tenant.id).limit(1)
    )).scalar_one_or_none()
    if bot is not None:
        title = (chat.title if chat else None) or "запрошенном чате"
        text = (
            f"❌ Ваша заявка на разблокировку в чате «{title}» отклонена администратором УК.\n"
            f"Блокировка остаётся в силе до её окончания."
        )
        if payload.note:
            text += f"\n\nКомментарий администратора: {payload.note}"
        await send_bot_text(
            session,
            bot_id=bot.id,
            chat_id_ext=req.external_chat_id_dm,
            text=text,
            log_kind="unblock_reject",
        )

    return await _enrich(session, req)
