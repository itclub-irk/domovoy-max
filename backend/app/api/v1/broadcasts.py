"""REST API для Модуля 3 — Broadcast.

Минимум: list + get + create (мгновенная или отложенная) + cancel + delete-all.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.v1.deps import AdminDep, OperatorDep, SessionDep, TenantDep, ViewerDep
from app.services.audit_service import write_audit_autocommit
from app.db.models.broadcast import (
    Broadcast,
    BroadcastDelivery,
    BroadcastFormat,
    BroadcastKind,
    BroadcastStatus,
    DeliveryStatus,
)
from app.db.models.core import Bot, BotStatus, Chat
from app.services import broadcast_jobs
from app.services.broadcast import BroadcastService
from app.services.broadcast_fanout import aggregate_status

router = APIRouter(prefix="/broadcasts", tags=["broadcasts"])


# ─── Schemas ──────────────────────────────────────────────────────────────


class DeliveryOut(BaseModel):
    id: uuid.UUID
    chat_id: uuid.UUID
    external_chat_id: int
    external_message_id: str | None
    status: DeliveryStatus
    error: str | None
    attempts: int
    sent_at: datetime | None
    model_config = {"from_attributes": True}


class BroadcastOut(BaseModel):
    id: uuid.UUID
    bot_id: uuid.UUID
    parent_id: uuid.UUID | None = None
    children_total: int = 0
    kind: BroadcastKind
    status: BroadcastStatus
    text: str
    format: BroadcastFormat
    target_chat_ids: list[uuid.UUID]
    scheduled_at: datetime | None
    sent_at: datetime | None
    cancelled_at: datetime | None
    deleted_at: datetime | None
    created_at: datetime
    deliveries: list[DeliveryOut] = []
    model_config = {"from_attributes": True}


class BroadcastListItem(BaseModel):
    id: uuid.UUID
    kind: BroadcastKind
    status: BroadcastStatus
    text_preview: str
    targets_total: int
    children_total: int = 0
    scheduled_at: datetime | None
    sent_at: datetime | None
    created_at: datetime


class BroadcastListResponse(BaseModel):
    items: list[BroadcastListItem]
    total: int
    limit: int
    offset: int


class BroadcastCreate(BaseModel):
    kind: BroadcastKind
    text: str = Field(min_length=1)
    format: BroadcastFormat = BroadcastFormat.markdown
    target_chat_ids: list[uuid.UUID] = []
    scheduled_at: datetime | None = None
    idempotency_key: uuid.UUID | None = None
    # Бот-отправитель. Можно не указывать, если у тенанта один активный бот
    # или если бота однозначно видно по целевым чатам.
    bot_id: uuid.UUID | None = None
    # Сегментный таргетинг (трек «Служба ЖКХ ИО»): geo/название/группы.
    # Если задан — целевые чаты вычисляются из фильтра (kind сохраняется как
    # multi_chat), target_chat_ids из запроса игнорируется.
    segment: "SegmentFilter | None" = None


class SegmentFilter(BaseModel):
    geo_city: str | None = None
    geo_municipality: str | None = None
    geo_district: str | None = None
    geo_uk_name: str | None = None
    title_query: str | None = None
    group_ids: list[uuid.UUID] = []


def _segment_is_empty(segment: SegmentFilter) -> bool:
    """Пустой фильтр = весь тенант: для рассылки это слишком широко."""
    return not any([
        segment.geo_city,
        segment.geo_municipality,
        segment.geo_district,
        segment.geo_uk_name,
        (segment.title_query or "").strip(),
        segment.group_ids,
    ])


class SegmentChatOut(BaseModel):
    id: uuid.UUID
    external_chat_id: int
    title: str | None
    geo_city: str | None
    geo_municipality: str | None
    geo_district: str | None
    geo_uk_name: str | None


async def _resolve_segment_chat_rows(
    session, *, tenant_id: uuid.UUID, bot: Bot, segment: SegmentFilter
) -> list[Chat]:
    """Чаты сегмента: активные одобренные групповые чаты этого бота + фильтры."""
    from app.db.models.region import ChatGroupLink

    q = select(Chat).where(
        Chat.tenant_id == tenant_id,
        Chat.bot_id == bot.id,
        Chat.is_active.is_(True),
        Chat.status == "active",
        Chat.chat_type != "dialog",
    )
    if segment.geo_city:
        q = q.where(Chat.geo_city == segment.geo_city)
    if segment.geo_municipality:
        q = q.where(Chat.geo_municipality == segment.geo_municipality)
    if segment.geo_district:
        q = q.where(Chat.geo_district == segment.geo_district)
    if segment.geo_uk_name:
        q = q.where(Chat.geo_uk_name == segment.geo_uk_name)
    if segment.title_query:
        q = q.where(Chat.title.ilike(f"%{segment.title_query}%"))
    if segment.group_ids:
        q = q.where(
            Chat.id.in_(
                select(ChatGroupLink.chat_id).where(
                    ChatGroupLink.group_id.in_(segment.group_ids)
                )
            )
        )
    rows = (await session.execute(q.order_by(Chat.title))).scalars().all()
    return list(rows)


# ─── Helpers ──────────────────────────────────────────────────────────────


async def _active_bots(session, *, tenant_id: uuid.UUID) -> list[Bot]:
    return list((await session.execute(
        select(Bot).where(
            Bot.tenant_id == tenant_id, Bot.status == BotStatus.active
        ).order_by(Bot.created_at.asc())
    )).scalars().all())


async def _resolve_sender_bot(session, *, tenant_id: uuid.UUID, payload: BroadcastCreate) -> Bot:
    """Определить бота-отправителя.

    Чат жёстко привязан к боту (uq_chats_bot_extid), поэтому доставить сообщение
    может только тот бот, который состоит в целевых чатах. Порядок: явный bot_id →
    вывод из целевых чатов → единственный активный бот тенанта. Если однозначно
    определить нельзя — 400, а не молчаливый выбор.
    """
    active_bots = await _active_bots(session, tenant_id=tenant_id)
    if not active_bots:
        raise HTTPException(status_code=400, detail="У тенанта нет активного бота")
    by_id = {b.id: b for b in active_bots}

    if payload.bot_id is not None:
        bot = by_id.get(payload.bot_id)
        if bot is None:
            raise HTTPException(
                status_code=400,
                detail="Бот не найден среди активных ботов тенанта",
            )
        return bot

    # Вывести бота из целевых чатов (для kind != all_chats).
    if payload.target_chat_ids:
        bot_ids = set((await session.execute(
            select(Chat.bot_id).where(
                Chat.id.in_(payload.target_chat_ids), Chat.tenant_id == tenant_id
            ).distinct()
        )).scalars().all())
        if len(bot_ids) > 1:
            raise HTTPException(
                status_code=400,
                detail="Целевые чаты принадлежат разным ботам — укажите bot_id "
                       "и выберите чаты одного бота",
            )
        if len(bot_ids) == 1:
            bot_id = bot_ids.pop()
            bot = by_id.get(bot_id)
            if bot is None:
                raise HTTPException(
                    status_code=400,
                    detail="Бот целевых чатов неактивен — рассылка невозможна",
                )
            return bot

    if len(active_bots) == 1:
        return active_bots[0]

    raise HTTPException(
        status_code=400,
        detail="У тенанта несколько активных ботов — укажите bot_id отправителя",
    )


async def _resolve_fanout_targets(
    session, *, tenant_id: uuid.UUID, segment: SegmentFilter
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Чаты сегмента в разрезе ботов: {bot_id: [chat_id]}.

    Бот, у которого в сегменте нет чатов, в результат не попадает — ребёнка
    для него не создаём.
    """
    targets: dict[uuid.UUID, list[uuid.UUID]] = {}
    for candidate in await _active_bots(session, tenant_id=tenant_id):
        rows = await _resolve_segment_chat_rows(
            session, tenant_id=tenant_id, bot=candidate, segment=segment
        )
        if rows:
            targets[candidate.id] = [c.id for c in rows]
    return targets


# ─── Endpoints ────────────────────────────────────────────────────────────


@router.get("", response_model=BroadcastListResponse)
async def list_broadcasts(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    status_filter: BroadcastStatus | None = Query(default=None, alias="status"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Список рассылок тенанта. Дети fan-out'а не показываются отдельно —
    родитель отдаёт агрегированный статус и суммарное число чатов."""
    from sqlalchemy import func
    base = select(Broadcast).where(
        Broadcast.tenant_id == tenant.id, Broadcast.parent_id.is_(None)
    )
    if status_filter is not None:
        base = base.where(Broadcast.status == status_filter)
    total = (await session.execute(
        select(func.count()).select_from(base.subquery())
    )).scalar_one()
    rows = (await session.execute(
        base.order_by(Broadcast.created_at.desc()).limit(limit).offset(offset)
    )).scalars().all()
    parent_ids = [r.id for r in rows]
    child_statuses: dict[uuid.UUID, list[BroadcastStatus]] = {}
    if parent_ids:
        child_rows = (await session.execute(
            select(Broadcast.parent_id, Broadcast.status).where(
                Broadcast.parent_id.in_(parent_ids)
            )
        )).all()
        for parent_id, child_status in child_rows:
            child_statuses.setdefault(parent_id, []).append(child_status)
    items = []
    for r in rows:
        kids = child_statuses.get(r.id, [])
        items.append(BroadcastListItem(
            id=r.id, kind=r.kind,
            status=aggregate_status(kids) if kids else r.status,
            text_preview=(r.text or "")[:200],
            targets_total=len(r.target_chat_ids or []),
            children_total=len(kids),
            scheduled_at=r.scheduled_at,
            sent_at=r.sent_at,
            created_at=r.created_at,
        ))
    return BroadcastListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/{broadcast_id}", response_model=BroadcastOut)
async def get_broadcast(
    broadcast_id: uuid.UUID,
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(
        select(Broadcast).where(
            Broadcast.id == broadcast_id, Broadcast.tenant_id == tenant.id
        ).options(selectinload(Broadcast.deliveries))
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    out = BroadcastOut.model_validate(row)
    child_rows = (await session.execute(
        select(Broadcast.id, Broadcast.status).where(Broadcast.parent_id == row.id)
    )).all()
    if child_rows:
        child_ids = [cid for cid, _ in child_rows]
        child_deliveries = (await session.execute(
            select(BroadcastDelivery).where(
                BroadcastDelivery.broadcast_id.in_(child_ids)
            )
        )).scalars().all()
        out.deliveries = list(out.deliveries) + [
            DeliveryOut.model_validate(d) for d in child_deliveries
        ]
        out.status = aggregate_status([st for _, st in child_rows])
        out.children_total = len(child_rows)
    return out


@router.post(
    "",
    response_model=BroadcastOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_broadcast(
    payload: BroadcastCreate,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    bc_service = BroadcastService()

    if payload.segment is not None and _segment_is_empty(payload.segment):
        raise HTTPException(
            status_code=400,
            detail="Пустой сегмент: укажите хотя бы один фильтр",
        )

    # Fan-out: сегмент без явного bot_id и несколько активных ботов — чаты
    # сегмента принадлежат разным ботам, одним ботом их не доставить.
    fanout_targets: dict[uuid.UUID, list[uuid.UUID]] | None = None
    if payload.segment is not None and payload.bot_id is None:
        active_bots = await _active_bots(session, tenant_id=tenant.id)
        if len(active_bots) > 1:
            fanout_targets = await _resolve_fanout_targets(
                session, tenant_id=tenant.id, segment=payload.segment
            )
            if not fanout_targets:
                raise HTTPException(status_code=400, detail="No target chats")

    if fanout_targets is not None:
        if payload.scheduled_at is not None:
            if payload.scheduled_at.tzinfo is None:
                raise HTTPException(
                    status_code=400,
                    detail="scheduled_at must be timezone-aware",
                )
            if payload.scheduled_at <= datetime.now(tz=timezone.utc):
                raise HTTPException(status_code=400, detail="scheduled_at is in the past")
        targets_total = sum(len(ids) for ids in fanout_targets.values())
        try:
            parent = await bc_service.create_fanout(
                tenant_id=tenant.id, author_external_id=0,
                kind=BroadcastKind.multi_chat, targets_by_bot=fanout_targets,
                text=payload.text, format_=payload.format,
                scheduled_at_utc=payload.scheduled_at,
                idempotency_key=payload.idempotency_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        await write_audit_autocommit(
            tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="broadcast.create", target_type="broadcast", target_id=str(parent.id),
            payload={
                "kind": BroadcastKind.multi_chat.value,
                "targets_total": targets_total,
                "scheduled_at": payload.scheduled_at.isoformat() if payload.scheduled_at else None,
                "text_preview": (payload.text or "")[:160],
                "text_len": len(payload.text or ""),
                "bot_id": None,
                "fanout_bots": [str(bid) for bid in fanout_targets],
                "segment": payload.segment.model_dump() if payload.segment else None,
            },
        )
        out = BroadcastOut.model_validate(
            (await session.execute(
                select(Broadcast).where(Broadcast.id == parent.id)
                .options(selectinload(Broadcast.deliveries))
            )).scalar_one()
        )
        out.children_total = len(fanout_targets)
        return out

    bot = await _resolve_sender_bot(session, tenant_id=tenant.id, payload=payload)

    # Резолвим target_chat_uuids в зависимости от kind
    kind = payload.kind
    target_uuids = list(payload.target_chat_ids)
    if payload.segment is not None:
        rows = await _resolve_segment_chat_rows(
            session, tenant_id=tenant.id, bot=bot, segment=payload.segment
        )
        target_uuids = [c.id for c in rows]
        kind = BroadcastKind.multi_chat
    elif payload.kind == BroadcastKind.all_chats:
        # Только одобренные групповые чаты этого бота: status='active' — гейт
        # одобрения (is_active его не заменяет), dialog — личная переписка жителя,
        # массовым анонсам там не место.
        all_chats = (await session.execute(
            select(Chat.id).where(
                Chat.bot_id == bot.id,
                Chat.is_active.is_(True),
                Chat.status == "active",
                Chat.chat_type != "dialog",
            )
        )).scalars().all()
        target_uuids = list(all_chats)
    if not target_uuids:
        raise HTTPException(status_code=400, detail="No target chats")

    # Цели обязаны принадлежать этому тенанту и боту-отправителю: иначе бот
    # физически не сможет доставить (он не состоит в чужом чате).
    valid_ids = set((await session.execute(
        select(Chat.id).where(
            Chat.id.in_(target_uuids),
            Chat.tenant_id == tenant.id,
            Chat.bot_id == bot.id,
        )
    )).scalars().all())
    foreign = [str(cid) for cid in target_uuids if cid not in valid_ids]
    if foreign:
        raise HTTPException(
            status_code=400,
            detail="Чаты недоступны боту-отправителю: " + ", ".join(foreign[:5]),
        )

    if payload.scheduled_at is not None:
        if payload.scheduled_at <= datetime.now(tz=timezone.utc):
            raise HTTPException(status_code=400, detail="scheduled_at is in the past")
        bc = await bc_service.schedule(
            tenant_id=tenant.id, bot_id=bot.id, author_external_id=0,
            kind=kind, target_chat_uuids=target_uuids,
            text=payload.text, format_=payload.format,
            scheduled_at_utc=payload.scheduled_at,
        )
    else:
        bc = await bc_service.create_and_queue(
            tenant_id=tenant.id, bot_id=bot.id, author_external_id=0,
            kind=kind, target_chat_uuids=target_uuids,
            text=payload.text, format_=payload.format,
            idempotency_key=payload.idempotency_key,
        )

    # BroadcastService открывает свою сессию и коммитит → пишем audit отдельно.
    await write_audit_autocommit(
        tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="broadcast.create", target_type="broadcast", target_id=str(bc.id),
        payload={
            "kind": kind.value,
            "targets_total": len(target_uuids),
            "scheduled_at": payload.scheduled_at.isoformat() if payload.scheduled_at else None,
            "text_preview": (payload.text or "")[:160],
            "text_len": len(payload.text or ""),
            "bot_id": str(bot.id),
            "segment": payload.segment.model_dump() if payload.segment else None,
        },
    )

    # Возвращаем с deliveries — перечитываем
    row = (await session.execute(
        select(Broadcast).where(Broadcast.id == bc.id)
        .options(selectinload(Broadcast.deliveries))
    )).scalar_one()
    return row


@router.post("/segment/preview", response_model=list[SegmentChatOut])
async def preview_segment(
    payload: SegmentFilter,
    _: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    bot_id: uuid.UUID | None = Query(default=None),
):
    """Предпросмотр сегмента: какие чаты попадут в рассылку по фильтру.

    Без bot_id при нескольких активных ботах — объединение чатов всех ботов
    (так и будет отправлено: fan-out по ботам).
    """
    if bot_id is None:
        active_bots = await _active_bots(session, tenant_id=tenant.id)
        if len(active_bots) > 1:
            seen: dict[uuid.UUID, Chat] = {}
            for candidate in active_bots:
                for chat in await _resolve_segment_chat_rows(
                    session, tenant_id=tenant.id, bot=candidate, segment=payload
                ):
                    seen.setdefault(chat.id, chat)
            rows = list(seen.values())
        else:
            probe = BroadcastCreate(
                kind=BroadcastKind.multi_chat, text="preview", bot_id=bot_id
            )
            bot = await _resolve_sender_bot(session, tenant_id=tenant.id, payload=probe)
            rows = await _resolve_segment_chat_rows(
                session, tenant_id=tenant.id, bot=bot, segment=payload
            )
    else:
        probe = BroadcastCreate(kind=BroadcastKind.multi_chat, text="preview", bot_id=bot_id)
        bot = await _resolve_sender_bot(session, tenant_id=tenant.id, payload=probe)
        rows = await _resolve_segment_chat_rows(
            session, tenant_id=tenant.id, bot=bot, segment=payload
        )
    return [
        SegmentChatOut(
            id=c.id, external_chat_id=c.external_chat_id, title=c.title,
            geo_city=c.geo_city, geo_municipality=c.geo_municipality,
            geo_district=c.geo_district, geo_uk_name=c.geo_uk_name,
        )
        for c in rows
    ]


@router.post("/{broadcast_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_broadcast(
    broadcast_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(
        select(Broadcast).where(
            Broadcast.id == broadcast_id, Broadcast.tenant_id == tenant.id
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    ok = await BroadcastService().cancel(row.id)
    if not ok:
        raise HTTPException(status_code=409, detail="Broadcast is not in queued state")
    await write_audit_autocommit(
        tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="broadcast.cancel", target_type="broadcast", target_id=str(row.id),
        payload={"kind": row.kind.value, "text_preview": (row.text or "")[:160]},
    )


class BroadcastEditIn(BaseModel):
    text: str = Field(min_length=1)


class BroadcastJobOut(BaseModel):
    job_id: uuid.UUID
    action: str
    broadcast_id: uuid.UUID
    broadcasts_total: int
    deliveries_total: int


def _job_out(meta: dict) -> BroadcastJobOut:
    return BroadcastJobOut(
        job_id=meta["job_id"],
        action=meta["action"],
        broadcast_id=meta["broadcast_id"],
        broadcasts_total=meta["broadcasts_total"],
        deliveries_total=meta["deliveries_total"],
    )


@router.post("/{broadcast_id}/edit", response_model=BroadcastJobOut)
async def edit_broadcast(
    broadcast_id: uuid.UUID,
    payload: BroadcastEditIn,
    actor: OperatorDep,
    tenant: TenantDep,
):
    """Редактировать текст уже разосланной рассылки во всех чатах.

    Работает по deliveries с сохранёнными external_message_id. Обход доставок
    выполняется фоновым job'ом; статус — GET /broadcasts/jobs/{id}.
    """
    try:
        meta = await broadcast_jobs.start_job(
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            broadcast_id=broadcast_id,
            action="edit",
            new_text=payload.text,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return _job_out(meta)


@router.post("/{broadcast_id}/revoke", response_model=BroadcastJobOut)
async def revoke_broadcast(
    broadcast_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
):
    """Отозвать (удалить) разосланные сообщения во всех чатах — фоновым job'ом."""
    try:
        meta = await broadcast_jobs.start_job(
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            broadcast_id=broadcast_id,
            action="revoke",
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Broadcast not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return _job_out(meta)


@router.get("/jobs/{job_id}")
async def broadcast_job_status(
    job_id: uuid.UUID,
    _: ViewerDep,
    tenant: TenantDep,
):
    """Статус фоновой правки/отзыва рассылки (job живёт в Redis 24 ч)."""
    meta = await broadcast_jobs.get_job(tenant_id=tenant.id, job_id=job_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Job не найден или истёк")
    return meta
