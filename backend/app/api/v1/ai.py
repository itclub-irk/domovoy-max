"""API: ИИ-помощник — статус, модели, настройки тенанта, метрики, лог, FAQ.

Эндпоинты:
- GET  /ai/status          — доступность Ollama + текущие настройки тенанта
- GET  /ai/models          — список моделей из Ollama /api/tags
- PATCH /ai/settings       — изменить ai.enabled / ai.model тенанта (tenant_admin+)
- GET  /ai/metrics         — агрегированные метрики за период (по умолчанию 24h)
- GET  /ai/log             — последние N запросов (limit default 20, max 100)
- GET  /ai/faq             — список FAQ-записей тенанта (без soft-deleted)
- POST /ai/faq             — создать (operator+)
- PUT  /ai/faq/{id}        — обновить (operator+)
- DELETE /ai/faq/{id}      — soft-delete (operator+)

API ответов ИИ-помощника и административного просмотра истории.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import structlog
import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm.attributes import flag_modified

from app.api.v1.deps import OperatorDep, SessionDep, TenantAdminDep, TenantDep
from app.config import settings
from app.db.models.ai import AiLog, FaqEntry
from app.db.models.core import Bot, Tenant
from app.services.ai_service import invalidate_context
from app.services.audit_service import write_audit

log = structlog.get_logger()

router = APIRouter(prefix="/ai", tags=["ai"])


# ── DTO ──────────────────────────────────────────────────────────────────


class AiStatusOut(BaseModel):
    """Сводный статус: доступность Ollama + настройки тенанта."""

    ollama_available: bool
    ollama_base_url: str
    ollama_version: str | None = None
    ollama_error: str | None = None
    default_model: str
    ai_enabled: bool
    tenant_model: str | None  # null = использовать default_model


class AiModelOut(BaseModel):
    name: str
    size_gb: float | None = None
    family: str | None = None


class AiModelsOut(BaseModel):
    available: bool
    error: str | None = None
    models: list[AiModelOut]


class AiSettingsPatchIn(BaseModel):
    enabled: bool | None = None
    model: str | None = None  # пустая строка через None — сбросить на default


# ── handlers ─────────────────────────────────────────────────────────────


def _ai_block(tenant: Tenant) -> dict:
    s = tenant.settings or {}
    return s.get("ai") or {}


@router.get("/status", response_model=AiStatusOut)
async def ai_status(_: OperatorDep, tenant: TenantDep) -> AiStatusOut:
    ai = _ai_block(tenant)
    enabled = bool(ai.get("enabled", False))
    tenant_model = ai.get("model") or None

    ollama_version: str | None = None
    ollama_available = False
    err: str | None = None
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            r = await client.get(f"{settings.ollama_base_url}/api/version")
            r.raise_for_status()
            ollama_version = r.json().get("version")
            ollama_available = True
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log.warning("ai.status.ollama_ping_failed", error=err)

    return AiStatusOut(
        ollama_available=ollama_available,
        ollama_base_url=settings.ollama_base_url,
        ollama_version=ollama_version,
        ollama_error=err,
        default_model=settings.ollama_default_model,
        ai_enabled=enabled,
        tenant_model=tenant_model,
    )


@router.get("/models", response_model=AiModelsOut)
async def ai_models(_: OperatorDep) -> AiModelsOut:
    """Список моделей с Ollama — для UI-селектора."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f"{settings.ollama_base_url}/api/tags")
            r.raise_for_status()
            data = r.json()
    except Exception as exc:
        log.warning("ai.models.fetch_failed", error=str(exc))
        return AiModelsOut(available=False, error=f"{type(exc).__name__}: {exc}", models=[])

    items: list[AiModelOut] = []
    for m in data.get("models") or []:
        size_b = m.get("size")
        size_gb = round(size_b / (1024**3), 2) if isinstance(size_b, int) else None
        family = (m.get("details") or {}).get("family")
        items.append(AiModelOut(name=m.get("name") or "?", size_gb=size_gb, family=family))
    items.sort(key=lambda x: x.name)
    return AiModelsOut(available=True, models=items)


@router.patch("/settings", response_model=AiStatusOut)
async def ai_patch_settings(
    payload: AiSettingsPatchIn,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
) -> AiStatusOut:
    """Изменить ai-блок настроек тенанта. tenant_admin + superadmin."""
    if payload.enabled is None and payload.model is None:
        raise HTTPException(status_code=400, detail="Нечего менять")

    t = (await session.execute(select(Tenant).where(Tenant.id == tenant.id))).scalar_one()
    s = dict(t.settings or {})
    ai = dict(s.get("ai") or {})

    changes: dict = {}
    if payload.enabled is not None:
        before = bool(ai.get("enabled", False))
        ai["enabled"] = bool(payload.enabled)
        if before != ai["enabled"]:
            changes["enabled"] = {"before": before, "after": ai["enabled"]}
    if payload.model is not None:
        before_m = ai.get("model")
        # Пустая строка = сброс на default-модель из env
        new_m = payload.model.strip() or None
        ai["model"] = new_m
        if before_m != new_m:
            changes["model"] = {"before": before_m, "after": new_m}

    s["ai"] = ai
    t.settings = s
    flag_modified(t, "settings")

    if changes:
        await write_audit(
            session,
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            action="ai.settings_update",
            target_type="tenant",
            target_id=str(tenant.id),
            payload=changes,
        )
    await session.commit()

    invalidate_context(tenant.id)
    log.info(
        "ai.settings_updated",
        tenant_id=str(tenant.id), actor=str(actor.user_id),
        changes=list(changes.keys()),
    )

    return await ai_status(actor, tenant)


# ── Метрики и лог ────────────────────────────────────────────────────────


class AiMetricsOut(BaseModel):
    period_hours: int
    total: int
    fallback_count: int
    avg_latency_ms: int | None
    p95_latency_ms: int | None


class AiLogItemOut(BaseModel):
    id: str
    ts: datetime
    source: str
    external_user_id: int | None
    question_text: str
    answer_text: str
    latency_ms: int
    model: str
    fallback: bool


class AiLogOut(BaseModel):
    items: list[AiLogItemOut]


@router.get("/metrics", response_model=AiMetricsOut)
async def ai_metrics(
    _: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    period_hours: int = Query(24, ge=1, le=168),
) -> AiMetricsOut:
    since = datetime.now(timezone.utc) - timedelta(hours=period_hours)
    base = select(AiLog).where(AiLog.tenant_id == tenant.id, AiLog.ts >= since)

    total = (
        await session.execute(select(func.count()).select_from(base.subquery()))
    ).scalar_one()
    fallback_count = (
        await session.execute(
            select(func.count())
            .select_from(base.where(AiLog.fallback.is_(True)).subquery())
        )
    ).scalar_one()
    avg_latency = (
        await session.execute(
            select(func.avg(AiLog.latency_ms)).where(AiLog.tenant_id == tenant.id, AiLog.ts >= since)
        )
    ).scalar()
    # p95 — через percentile_cont (PostgreSQL); если строк нет — None
    p95 = (
        await session.execute(
            select(
                func.percentile_cont(0.95).within_group(AiLog.latency_ms.asc())
            ).where(AiLog.tenant_id == tenant.id, AiLog.ts >= since)
        )
    ).scalar()

    return AiMetricsOut(
        period_hours=period_hours,
        total=int(total),
        fallback_count=int(fallback_count),
        avg_latency_ms=int(avg_latency) if avg_latency is not None else None,
        p95_latency_ms=int(p95) if p95 is not None else None,
    )


@router.get("/log", response_model=AiLogOut)
async def ai_log_list(
    _: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    limit: int = Query(20, ge=1, le=100),
) -> AiLogOut:
    rows = (
        await session.execute(
            select(AiLog)
            .where(AiLog.tenant_id == tenant.id)
            .order_by(AiLog.ts.desc())
            .limit(limit)
        )
    ).scalars().all()
    items = [
        AiLogItemOut(
            id=str(r.id),
            ts=r.ts,
            source=r.source,
            external_user_id=r.external_user_id,
            question_text=r.question_text,
            answer_text=r.answer_text,
            latency_ms=r.latency_ms,
            model=r.model,
            fallback=r.fallback,
        )
        for r in rows
    ]
    return AiLogOut(items=items)


# ── FAQ CRUD ─────────────────────────────────────────────────────────────


class FaqEntryOut(BaseModel):
    id: uuid.UUID
    question: str
    answer: str
    tags: list[str]
    # NULL = общая запись кабинета; <id> = своя у конкретного бота (юрлица).
    bot_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


class FaqEntryIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    answer: str = Field(min_length=3, max_length=4000)
    tags: list[str] = Field(default_factory=list)
    # None = общая для кабинета; иначе — привязка к боту (должен быть в этом тенанте).
    bot_id: uuid.UUID | None = None


async def _validate_faq_bot(
    session, tenant_id: uuid.UUID, bot_id: uuid.UUID | None
) -> None:
    """bot_id (если задан) должен принадлежать этому кабинету — иначе 400."""
    if bot_id is None:
        return
    exists = (
        await session.execute(
            select(Bot.id).where(Bot.id == bot_id, Bot.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    if exists is None:
        raise HTTPException(status_code=400, detail="bot_id не принадлежит этому кабинету")


@router.get("/faq", response_model=list[FaqEntryOut])
async def faq_list(
    _: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
) -> list[FaqEntryOut]:
    rows = (
        await session.execute(
            select(FaqEntry)
            .where(FaqEntry.tenant_id == tenant.id, FaqEntry.deleted_at.is_(None))
            .order_by(FaqEntry.updated_at.desc())
        )
    ).scalars().all()
    return [
        FaqEntryOut(
            id=r.id,
            question=r.question,
            answer=r.answer,
            tags=list(r.tags or []),
            bot_id=r.bot_id,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


@router.post("/faq", response_model=FaqEntryOut, status_code=201)
async def faq_create(
    payload: FaqEntryIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
) -> FaqEntryOut:
    await _validate_faq_bot(session, tenant.id, payload.bot_id)
    tags = _normalize_tags(payload.tags)
    entry = FaqEntry(
        tenant_id=tenant.id,
        bot_id=payload.bot_id,
        question=payload.question.strip(),
        answer=payload.answer.strip(),
        tags=tags,
        created_by_user_id=actor.user_id,
    )
    session.add(entry)
    await session.flush()
    await write_audit(
        session,
        tenant_id=tenant.id,
        actor_user_id=actor.user_id,
        action="faq.create",
        target_type="faq_entry",
        target_id=str(entry.id),
        payload={"question": entry.question[:200], "tags": tags, "bot_id": str(payload.bot_id) if payload.bot_id else None},
    )
    await session.commit()
    invalidate_context(tenant.id)
    return FaqEntryOut(
        id=entry.id, question=entry.question, answer=entry.answer,
        tags=tags, bot_id=entry.bot_id, created_at=entry.created_at, updated_at=entry.updated_at,
    )


@router.put("/faq/{entry_id}", response_model=FaqEntryOut)
async def faq_update(
    entry_id: uuid.UUID,
    payload: FaqEntryIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
) -> FaqEntryOut:
    entry = (
        await session.execute(
            select(FaqEntry).where(
                FaqEntry.id == entry_id,
                FaqEntry.tenant_id == tenant.id,
                FaqEntry.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise HTTPException(status_code=404, detail="FAQ not found")

    await _validate_faq_bot(session, tenant.id, payload.bot_id)
    tags = _normalize_tags(payload.tags)
    changes: dict = {}
    if entry.question != payload.question.strip():
        changes["question"] = True
    if entry.answer != payload.answer.strip():
        changes["answer"] = True
    if list(entry.tags or []) != tags:
        changes["tags"] = {"before": list(entry.tags or []), "after": tags}
    if entry.bot_id != payload.bot_id:
        changes["bot_id"] = {"before": str(entry.bot_id) if entry.bot_id else None,
                             "after": str(payload.bot_id) if payload.bot_id else None}

    entry.question = payload.question.strip()
    entry.answer = payload.answer.strip()
    entry.tags = tags
    entry.bot_id = payload.bot_id
    entry.updated_at = datetime.now(timezone.utc)

    if changes:
        await write_audit(
            session,
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            action="faq.update",
            target_type="faq_entry",
            target_id=str(entry.id),
            payload=changes,
        )
    await session.commit()
    invalidate_context(tenant.id)
    return FaqEntryOut(
        id=entry.id, question=entry.question, answer=entry.answer,
        tags=tags, bot_id=entry.bot_id, created_at=entry.created_at, updated_at=entry.updated_at,
    )


@router.delete("/faq/{entry_id}", status_code=204)
async def faq_delete(
    entry_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
) -> None:
    entry = (
        await session.execute(
            select(FaqEntry).where(
                FaqEntry.id == entry_id,
                FaqEntry.tenant_id == tenant.id,
                FaqEntry.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise HTTPException(status_code=404, detail="FAQ not found")
    entry.deleted_at = datetime.now(timezone.utc)
    await write_audit(
        session,
        tenant_id=tenant.id,
        actor_user_id=actor.user_id,
        action="faq.delete",
        target_type="faq_entry",
        target_id=str(entry.id),
        payload={"question": entry.question[:200]},
    )
    await session.commit()
    invalidate_context(tenant.id)


def _normalize_tags(tags: list[str]) -> list[str]:
    """Тримит, дедуплицирует, нижний регистр, отрезает длинные."""
    seen: set[str] = set()
    out: list[str] = []
    for t in tags or []:
        v = (t or "").strip().lower()[:64]
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out
