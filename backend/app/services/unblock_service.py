"""Заявки на разблокировку через ЛС бота.

`UnblockRequest` создаётся когда замьюченный пользователь пишет в личку боту
триггерную фразу. Решение принимается через `/api/v1/unblock-requests/{id}/approve`
или `.../reject` (tenant_admin + operator). При approve мут снимается через
`release_mute_core` (тот же путь, что для UI-кнопки в `Mutes.tsx`).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.core import Chat, Tenant, User, UserRole
from app.db.models.moderation import MuteState, UnblockRequest, Violation
from app.db.session import AsyncSessionLocal
from app.services.mute_semantics import RELEASED_LEVEL, active_mute_clause

log = structlog.get_logger()


# Триггер: содержит одну из этих подстрок (case-insensitive), длина 3+ символов
_UNBLOCK_TRIGGERS = (
    "разблок",
    "снять блок",
    "снимите блок",
    "сними блок",
    "убрать блок",
    "уберите блок",
    "убери блок",
    "сними мут",
    "снимите мут",
    "снять мут",
    "unmute",
    "разбан",
)

# Лимит: 2 запроса на пользователя за 7 дней
_REQUESTS_LIMIT = 2
_REQUESTS_WINDOW_DAYS = 7


def is_unblock_trigger(text: str | None) -> bool:
    if not text:
        return False
    s = text.lower()
    return any(t in s for t in _UNBLOCK_TRIGGERS)


@dataclass
class UnblockRequestResult:
    """Что сказать пользователю после попытки создать заявку."""
    reply_text: str
    created_ids: list[uuid.UUID]


async def _active_mutes(
    session: AsyncSession, *, tenant_id: uuid.UUID, external_user_id: int, now: datetime
) -> list[MuteState]:
    """Все активные муты пользователя в тенанте — по единому правилу
    `mute_semantics.active_mute_clause` (включая ручной бессрочный мут).
    """
    q = select(MuteState).where(
        MuteState.tenant_id == tenant_id,
        MuteState.external_user_id == external_user_id,
        active_mute_clause(now),
    )
    return list((await session.execute(q)).scalars().all())


async def create_unblock_request(
    *,
    tenant_id: uuid.UUID,
    external_user_id: int,
    external_chat_id_dm: int,
    requester_name: str | None,
    requester_username: str | None,
    message_text: str | None,
) -> UnblockRequestResult:
    """Создать заявки на разблокировку (по одной на каждый активный мут).

    Возвращает текст для ответа пользователю и список id созданных заявок.
    Идемпотентно: если уже есть pending-заявка по mute_state — не плодим дубли.
    """
    now = datetime.now(tz=timezone.utc)

    async with AsyncSessionLocal() as session:
        async with session.begin():
            # 1) Проверка лимита (по запросам за окно)
            window_start = now - timedelta(days=_REQUESTS_WINDOW_DAYS)
            recent_count = (await session.execute(
                select(func.count(UnblockRequest.id)).where(
                    UnblockRequest.tenant_id == tenant_id,
                    UnblockRequest.external_user_id == external_user_id,
                    UnblockRequest.created_at >= window_start,
                )
            )).scalar_one()
            if recent_count >= _REQUESTS_LIMIT:
                log.info(
                    "unblock.limit_hit",
                    tenant_id=str(tenant_id),
                    external_user_id=external_user_id,
                    recent_count=recent_count,
                )
                return UnblockRequestResult(
                    reply_text=(
                        f"❌ Превышен лимит обращений ({_REQUESTS_LIMIT} за {_REQUESTS_WINDOW_DAYS} дней). "
                        f"Дождитесь окончания блокировки или обратитесь к УК другим способом."
                    ),
                    created_ids=[],
                )

            # 2) Активные муты пользователя в этом тенанте
            mutes = await _active_mutes(
                session, tenant_id=tenant_id, external_user_id=external_user_id, now=now
            )
            if not mutes:
                return UnblockRequestResult(
                    reply_text="ℹ️ У вас нет действующих блокировок.",
                    created_ids=[],
                )

            # 3) Какие из них уже имеют pending-заявку?
            mute_ids = [m.id for m in mutes]
            existing_pending = (await session.execute(
                select(UnblockRequest.mute_state_id).where(
                    UnblockRequest.tenant_id == tenant_id,
                    UnblockRequest.mute_state_id.in_(mute_ids),
                    UnblockRequest.status == "pending",
                )
            )).scalars().all()
            pending_set = set(existing_pending)

            new_for_mutes = [m for m in mutes if m.id not in pending_set]
            already_pending = [m for m in mutes if m.id in pending_set]

            if not new_for_mutes:
                # Все муты уже на рассмотрении
                count = len(already_pending)
                return UnblockRequestResult(
                    reply_text=(
                        f"⏳ Заявка{'и' if count > 1 else ''} уже на рассмотрении "
                        f"({count} {'шт.' if count > 1 else 'шт'}). Дождитесь решения администратора УК."
                    ),
                    created_ids=[],
                )

            # 4) Подтянем chat-context (название чата) для информативного ответа
            chat_titles: dict[uuid.UUID, str] = {}
            chat_rows = (await session.execute(
                select(Chat).where(Chat.id.in_([m.chat_id for m in new_for_mutes]))
            )).scalars().all()
            for c in chat_rows:
                chat_titles[c.id] = c.title or f"чат #{c.external_chat_id}"

            # 5) Создаём заявки
            created: list[UnblockRequest] = []
            for m in new_for_mutes:
                req = UnblockRequest(
                    tenant_id=tenant_id,
                    mute_state_id=m.id,
                    external_user_id=external_user_id,
                    external_chat_id_dm=external_chat_id_dm,
                    requester_name=requester_name,
                    requester_username=requester_username,
                    message_text=message_text,
                    status="pending",
                )
                session.add(req)
                created.append(req)
            await session.flush()
            created_ids = [r.id for r in created]

            # Audit (system-actor — заявку подал сам пользователь, не админ)
            from app.services.audit_service import write_audit
            for r in created:
                await write_audit(
                    session,
                    tenant_id=tenant_id,
                    actor_user_id=None,
                    action="unblock.request_create",
                    target_type="unblock_request",
                    target_id=str(r.id),
                    payload={
                        "external_user_id": external_user_id,
                        "mute_state_id": str(r.mute_state_id),
                        "requester_name": requester_name,
                        "requester_username": requester_username,
                    },
                )

        # Ответ пользователю
        chats_part = ", ".join(f"«{chat_titles.get(m.chat_id, '?')}»" for m in new_for_mutes)
        if already_pending:
            tail = f" Ещё {len(already_pending)} ранее поданных уже на рассмотрении."
        else:
            tail = ""
        log.info(
            "unblock.requests_created",
            tenant_id=str(tenant_id), external_user_id=external_user_id,
            count=len(created_ids), mute_ids=[str(x) for x in mute_ids],
        )

        # Email-уведомление tenant_admin'ам тенанта — fire-and-forget, чтобы
        # не блокировать ответ боту (SMTP может тормозить).
        if created_ids:
            import asyncio as _asyncio
            _asyncio.create_task(_notify_admins_about_unblock(
                tenant_id=tenant_id,
                created_count=len(created_ids),
                chats_part=chats_part,
                requester_label=(
                    requester_username and f"@{requester_username}"
                    or requester_name
                    or f"id={external_user_id}"
                ),
                message_text=message_text,
            ))

        return UnblockRequestResult(
            reply_text=(
                f"✅ Принято. Передал администратору УК заявку на разблокировку в {chats_part}.{tail}\n"
                f"Я сообщу о решении сюда же."
            ),
            created_ids=created_ids,
        )


async def _notify_admins_about_unblock(
    *,
    tenant_id: uuid.UUID,
    created_count: int,
    chats_part: str,
    requester_label: str,
    message_text: str | None,
) -> None:
    """Email активным `tenant_admin`+ тенанта о новой заявке."""
    try:
        from app.config import settings
        from app.services.email_service import send_email

        async with AsyncSessionLocal() as s:
            tenant_row = (await s.execute(
                select(Tenant).where(Tenant.id == tenant_id)
            )).scalar_one_or_none()
            if tenant_row is None:
                return
            # Уведомляем tenant_admin и superadmin своего тенанта (superadmin
            # обычно не нужен, но он тоже может закрыть заявку)
            admins = (await s.execute(
                select(User).where(
                    User.tenant_id == tenant_id,
                    User.is_active.is_(True),
                    User.role.in_([UserRole.tenant_admin, UserRole.superadmin]),
                )
            )).scalars().all()

        emails = [u.email for u in admins if u.email and "@" in u.email]
        if not emails:
            log.info(
                "unblock.notify.no_admins",
                tenant_id=str(tenant_id),
            )
            return

        url = f"{settings.platform_base_url.rstrip('/')}/moderation/unblock-requests"
        snippet = (message_text or "").strip()
        if len(snippet) > 240:
            snippet = snippet[:240] + "…"
        if not snippet:
            snippet = "(без текста)"

        n_word = "заявку" if created_count == 1 else f"{created_count} заявок"
        subject = f"[Домовой Макс · {tenant_row.name}] Новая {n_word} на разблокировку"
        body = (
            f"Здравствуйте.\n\n"
            f"Пользователь {requester_label} подал {n_word} на разблокировку "
            f"в чат(ах): {chats_part}.\n\n"
            f"Текст обращения:\n«{snippet}»\n\n"
            f"Открыть в админ-консоли:\n{url}\n\n"
            f"— «Домовой Макс»\n"
            f"Чтобы выключить эти уведомления, обратитесь в поддержку платформы."
        )
        await send_email(to=emails, subject=subject, body_text=body)
    except Exception:
        log.exception("unblock.notify.failed", tenant_id=str(tenant_id))


async def release_mute_core(
    session: AsyncSession,
    *,
    mute: MuteState,
    actor_user_id: uuid.UUID | None,
    reason: str | None,
    action_label: str,
    audit_payload_extra: dict[str, Any] | None = None,
) -> str | None:
    """Снять мут + аудит. Возвращает прежнее `was_mute_until` ISO или None.

    Сброс `level` в 0 обязателен: `mute_until IS NULL` + `level > 0` — маркер
    бессрочного мута, без сброса снятый мут остаётся «активным».

    НЕ коммитит (вызывающий). НЕ трогает Redis (это делает caller, потому что
    нужен external_chat_id).
    """
    from app.services.audit_service import write_audit
    was_until = mute.mute_until.isoformat() if mute.mute_until else None
    was_level = mute.level
    mute.mute_until = None
    mute.level = RELEASED_LEVEL
    payload: dict[str, Any] = {
        "chat_id": str(mute.chat_id),
        "external_user_id": mute.external_user_id,
        "reason": reason,
        "was_mute_until": was_until,
        "level": was_level,
    }
    if audit_payload_extra:
        payload.update(audit_payload_extra)
    await write_audit(
        session,
        tenant_id=mute.tenant_id,
        actor_user_id=actor_user_id,
        action=action_label,
        target_type="mute",
        target_id=str(mute.id),
        payload=payload,
    )
    return was_until


async def release_mute_redis(
    redis_url: str, *, external_chat_id: int, external_user_id: int
) -> None:
    """Best-effort удаление Redis-ключа soft-mute."""
    try:
        r = Redis.from_url(redis_url, decode_responses=True)
        await r.delete(f"mute:{external_chat_id}:{external_user_id}")
        await r.aclose()
    except Exception as exc:
        log.warning("unblock.redis_clear_failed", error=str(exc))
