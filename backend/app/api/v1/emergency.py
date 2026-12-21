"""REST API для Модуля 2 — Emergency."""

from __future__ import annotations

import uuid
from datetime import datetime, time

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.api.v1.deps import AdminDep, SessionDep, TenantAdminDep, TenantDep
from app.db.models.core import Bot
from app.services.audit_service import write_audit
from app.services.ai_service import invalidate_context
from app.services.emergency_db import invalidate_emergency
from app.db.models.emergency import (
    EmergencyContact,
    MatchMode,
    ServiceType,
    Topic,
    Trigger,
    TriggerLog,
)

router = APIRouter(prefix="/emergency", tags=["emergency"])


def _invalidate_caches(tenant_id: uuid.UUID) -> None:
    """Сбросить оба кэша, зависящих от справочника экстренных служб.

    - ``invalidate_emergency`` — кэш тем/триггеров/контактов, по которому бот
      отвечает на сообщения (auto-reply).
    - ``invalidate_context`` — AI-контекст: в него тоже входят контакты служб,
      поэтому после правок его нужно перечитать.
    """
    invalidate_emergency(tenant_id)
    invalidate_context(tenant_id)


# ─── Contacts ─────────────────────────────────────────────────────────────


class ContactOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    phone: str
    service_type: ServiceType
    priority: int
    active: bool
    # None — контакт общий для всех ботов кабинета; иначе — только для этого бота
    # (переопределяет общий с тем же code). Нужно, когда в кабинете несколько
    # юрлиц УК со своими АДС.
    bot_id: uuid.UUID | None = None
    model_config = {"from_attributes": True}


class ContactUpdate(BaseModel):
    name: str | None = None
    phone: str | None = None
    service_type: ServiceType | None = None
    priority: int | None = None
    active: bool | None = None


@router.get("/contacts", response_model=list[ContactOut])
async def list_contacts(_: AdminDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(
        select(EmergencyContact).where(EmergencyContact.tenant_id == tenant.id)
        .order_by(EmergencyContact.priority.desc(), EmergencyContact.code.asc())
    )).scalars().all()
    return rows


@router.put("/contacts/{contact_id}", response_model=ContactOut)
async def update_contact(
    contact_id: uuid.UUID,
    payload: ContactUpdate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(
        select(EmergencyContact).where(
            EmergencyContact.id == contact_id,
            EmergencyContact.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    diff: dict = {}
    if payload.name is not None and payload.name != row.name:
        diff["name"] = {"old": row.name, "new": payload.name}
        row.name = payload.name
    if payload.phone is not None and payload.phone != row.phone:
        diff["phone"] = {"old": row.phone, "new": payload.phone}
        row.phone = payload.phone
    if payload.service_type is not None and payload.service_type != row.service_type:
        diff["service_type"] = {"old": row.service_type.value, "new": payload.service_type.value}
        row.service_type = payload.service_type
    if payload.priority is not None and payload.priority != row.priority:
        diff["priority"] = {"old": row.priority, "new": payload.priority}
        row.priority = payload.priority
    if payload.active is not None and payload.active != row.active:
        diff["active"] = {"old": row.active, "new": payload.active}
        row.active = payload.active
    if diff:
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="emergency.contact_update", target_type="emergency_contact",
            target_id=str(row.id),
            payload={"code": row.code, "changes": diff},
        )
    await session.commit()
    await session.refresh(row)
    if diff:
        _invalidate_caches(tenant.id)
    return row


class ContactCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    phone: str = Field(default="pending", max_length=64)
    service_type: ServiceType = ServiceType.other
    priority: int = Field(default=100, ge=0)
    active: bool = True
    # Код-идентификатор для подстановки {contact:CODE} в шаблоны тем.
    # Если не задан — генерируем уникальный автоматически.
    code: str | None = Field(default=None, max_length=64)
    # None — общий контакт кабинета; иначе — только для указанного бота.
    bot_id: uuid.UUID | None = None


@router.post("/contacts", response_model=ContactOut, status_code=status.HTTP_201_CREATED)
async def create_contact(
    payload: ContactCreate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Создать контакт службы (tenant_admin+).

    `bot_id=None` — общий контакт кабинета. `bot_id=<id>` — контакт конкретного
    бота: переопределяет общий с тем же `code` (например, своя АДС у второго
    юрлица УК).
    """
    code = (payload.code or "").strip() or f"C_{uuid.uuid4().hex[:8].upper()}"
    phone = payload.phone.strip() or "pending"
    if payload.bot_id is not None:
        # Чужой бот сюда попасть не должен: контакт уехал бы в другой кабинет.
        owns = (await session.execute(
            select(Bot.id).where(Bot.id == payload.bot_id, Bot.tenant_id == tenant.id)
        )).scalar_one_or_none()
        if owns is None:
            raise HTTPException(status_code=400, detail="Бот не найден в этом кабинете")
    row = EmergencyContact(
        tenant_id=tenant.id,
        bot_id=payload.bot_id,
        code=code,
        name=payload.name.strip(),
        phone=phone,
        service_type=payload.service_type,
        priority=payload.priority,
        # «pending»/пустой телефон → контакт неактивен (как в UI правки телефона)
        active=payload.active and phone != "pending",
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        scope = "для этого бота" if payload.bot_id is not None else "как общий для кабинета"
        raise HTTPException(
            status_code=409,
            detail=f"Контакт с кодом «{code}» уже заведён {scope}",
        )
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="emergency.contact_create", target_type="emergency_contact",
        target_id=str(row.id),
        payload={
            "code": row.code, "name": row.name, "phone": row.phone,
            "bot_id": str(row.bot_id) if row.bot_id else None,
        },
    )
    await session.commit()
    await session.refresh(row)
    _invalidate_caches(tenant.id)
    return row


@router.delete("/contacts/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_contact(
    contact_id: uuid.UUID,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
    force: bool = False,
):
    """Удалить контакт (tenant_admin+).

    Если контакт упоминается в шаблонах тем как ``{contact:CODE}`` — по умолчанию
    возвращаем 409 со списком тем. Удалить всё равно можно с ``?force=true``;
    тогда в этих темах подстановка станет «[не задано]».
    """
    row = (await session.execute(
        select(EmergencyContact).where(
            EmergencyContact.id == contact_id,
            EmergencyContact.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Contact not found")

    ref_topics = (await session.execute(
        select(Topic.name).where(
            Topic.tenant_id == tenant.id,
            Topic.response_template.like(f"%{{contact:{row.code}%"),
        )
    )).scalars().all()
    if ref_topics and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Контакт используется в шаблонах тем",
                "code": row.code,
                "topics": list(ref_topics),
            },
        )

    code = row.code
    await session.delete(row)
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="emergency.contact_delete", target_type="emergency_contact",
        target_id=str(contact_id),
        payload={"code": code, "forced": bool(ref_topics)},
    )
    await session.commit()
    _invalidate_caches(tenant.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ─── Topics & Triggers ────────────────────────────────────────────────────


class TriggerOut(BaseModel):
    id: uuid.UUID
    phrase: str
    match_mode: MatchMode
    min_similarity: float | None
    active: bool
    model_config = {"from_attributes": True}


class TopicOut(BaseModel):
    id: uuid.UUID
    name: str
    response_template: str
    priority: int
    cooldown_seconds: int
    time_window_start: time | None
    time_window_end: time | None
    active: bool
    triggers: list[TriggerOut]
    model_config = {"from_attributes": True}


class TopicListItem(BaseModel):
    id: uuid.UUID
    name: str
    priority: int
    cooldown_seconds: int
    time_window_start: time | None
    time_window_end: time | None
    active: bool
    triggers_count: int


@router.get("/topics", response_model=list[TopicListItem])
async def list_topics(_: AdminDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(
        select(Topic).where(Topic.tenant_id == tenant.id)
        .options(selectinload(Topic.triggers))
        .order_by(Topic.priority.desc(), Topic.name.asc())
    )).scalars().all()
    return [
        TopicListItem(
            id=r.id, name=r.name, priority=r.priority,
            cooldown_seconds=r.cooldown_seconds,
            time_window_start=r.time_window_start,
            time_window_end=r.time_window_end,
            active=r.active,
            triggers_count=len(r.triggers),
        )
        for r in rows
    ]


@router.get("/topics/{topic_id}", response_model=TopicOut)
async def get_topic(
    topic_id: uuid.UUID,
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(
        select(Topic).where(Topic.id == topic_id, Topic.tenant_id == tenant.id)
        .options(selectinload(Topic.triggers))
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Topic not found")
    return row


class TopicCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    response_template: str = Field(min_length=1)
    priority: int = Field(default=100, ge=0)
    cooldown_seconds: int = Field(default=600, ge=0)
    time_window_start: time | None = None
    time_window_end: time | None = None
    active: bool = True


class TopicUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    response_template: str | None = Field(default=None, min_length=1)
    priority: int | None = Field(default=None, ge=0)
    cooldown_seconds: int | None = Field(default=None, ge=0)
    time_window_start: time | None = None
    time_window_end: time | None = None
    active: bool | None = None


async def _load_topic(session, tenant_id: uuid.UUID, topic_id: uuid.UUID) -> Topic:
    row = (await session.execute(
        select(Topic).where(Topic.id == topic_id, Topic.tenant_id == tenant_id)
        .options(selectinload(Topic.triggers))
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Topic not found")
    return row


@router.post("/topics", response_model=TopicOut, status_code=status.HTTP_201_CREATED)
async def create_topic(
    payload: TopicCreate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Создать тему с шаблоном ответа (tenant_admin+). Триггеры добавляются отдельно."""
    row = Topic(
        tenant_id=tenant.id,
        name=payload.name.strip(),
        response_template=payload.response_template,
        priority=payload.priority,
        cooldown_seconds=payload.cooldown_seconds,
        time_window_start=payload.time_window_start,
        time_window_end=payload.time_window_end,
        active=payload.active,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail=f"Тема «{payload.name.strip()}» уже существует")
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="emergency.topic_create", target_type="emergency_topic",
        target_id=str(row.id), payload={"name": row.name},
    )
    await session.commit()
    row = await _load_topic(session, tenant.id, row.id)
    _invalidate_caches(tenant.id)
    return row


@router.put("/topics/{topic_id}", response_model=TopicOut)
async def update_topic(
    topic_id: uuid.UUID,
    payload: TopicUpdate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Изменить тему (tenant_admin+). Передаются только меняемые поля."""
    row = await _load_topic(session, tenant.id, topic_id)
    data = payload.model_dump(exclude_unset=True)
    changes: dict = {}
    for field, value in data.items():
        if field == "name" and isinstance(value, str):
            value = value.strip()
        old = getattr(row, field)
        if old != value:
            changes[field] = {"old": str(old), "new": str(value)}
            setattr(row, field, value)
    if changes:
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Тема с таким именем уже существует")
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="emergency.topic_update", target_type="emergency_topic",
            target_id=str(row.id), payload={"name": row.name, "changes": changes},
        )
        await session.commit()
    row = await _load_topic(session, tenant.id, topic_id)
    if changes:
        _invalidate_caches(tenant.id)
    return row


@router.delete("/topics/{topic_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_topic(
    topic_id: uuid.UUID,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Удалить тему вместе с её триггерами (tenant_admin+)."""
    row = await _load_topic(session, tenant.id, topic_id)
    name = row.name
    await session.delete(row)
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="emergency.topic_delete", target_type="emergency_topic",
        target_id=str(topic_id), payload={"name": name},
    )
    await session.commit()
    _invalidate_caches(tenant.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ─── Triggers (CRUD внутри темы) ───────────────────────────────────────────


class TriggerCreate(BaseModel):
    phrase: str = Field(min_length=1, max_length=255)
    active: bool = True
    # Движок исполняет только substring; lemma/fuzzy API отклоняет (400),
    # чтобы оператор не создал «молча неработающий» триггер.
    match_mode: MatchMode = MatchMode.substring


class TriggerUpdate(BaseModel):
    phrase: str | None = Field(default=None, min_length=1, max_length=255)
    active: bool | None = None
    match_mode: MatchMode | None = None


_UNSUPPORTED_MODE_DETAIL = (
    "Режим сопоставления «{mode}» пока не поддерживается: движок ищет только "
    "подстроку без учёта регистра (substring)."
)


def _ensure_supported_match_mode(mode: MatchMode) -> None:
    if mode != MatchMode.substring:
        raise HTTPException(
            status_code=400,
            detail=_UNSUPPORTED_MODE_DETAIL.format(mode=mode.value),
        )


async def _load_trigger(session, tenant_id: uuid.UUID, trigger_id: uuid.UUID) -> Trigger:
    row = (await session.execute(
        select(Trigger).join(Topic, Trigger.topic_id == Topic.id)
        .where(Trigger.id == trigger_id, Topic.tenant_id == tenant_id)
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Trigger not found")
    return row


@router.post(
    "/topics/{topic_id}/triggers",
    response_model=TriggerOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_trigger(
    topic_id: uuid.UUID,
    payload: TriggerCreate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Добавить триггер-фразу к теме (tenant_admin+).

    Режим срабатывания — только ``substring`` (поиск подстроки без учёта
    регистра). ``lemma``/``fuzzy`` движок не исполняет, поэтому такие режимы
    отклоняются с 400, а не создаются «молча неработающими».
    """
    _ensure_supported_match_mode(payload.match_mode)
    topic = await _load_topic(session, tenant.id, topic_id)
    row = Trigger(
        topic_id=topic.id,
        phrase=payload.phrase.strip(),
        match_mode=MatchMode.substring,
        active=payload.active,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Такая фраза в этой теме уже есть")
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="emergency.trigger_create", target_type="emergency_trigger",
        target_id=str(row.id), payload={"topic": topic.name, "phrase": row.phrase},
    )
    await session.commit()
    await session.refresh(row)
    _invalidate_caches(tenant.id)
    return row


@router.put("/triggers/{trigger_id}", response_model=TriggerOut)
async def update_trigger(
    trigger_id: uuid.UUID,
    payload: TriggerUpdate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Изменить фразу, активность или режим триггера (tenant_admin+).

    Неподдерживаемый режим (lemma/fuzzy) — 400. Сменить режим на substring
    можно: это чинит legacy-триггер, созданный в обход API.
    """
    if payload.match_mode is not None:
        _ensure_supported_match_mode(payload.match_mode)
    row = await _load_trigger(session, tenant.id, trigger_id)
    changes: dict = {}
    if payload.phrase is not None and payload.phrase.strip() != row.phrase:
        changes["phrase"] = {"old": row.phrase, "new": payload.phrase.strip()}
        row.phrase = payload.phrase.strip()
    if payload.active is not None and payload.active != row.active:
        changes["active"] = {"old": row.active, "new": payload.active}
        row.active = payload.active
    if payload.match_mode is not None and payload.match_mode != row.match_mode:
        changes["match_mode"] = {
            "old": row.match_mode.value, "new": payload.match_mode.value,
        }
        row.match_mode = payload.match_mode
    if changes:
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Такая фраза в этой теме уже есть")
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="emergency.trigger_update", target_type="emergency_trigger",
            target_id=str(row.id), payload={"changes": changes},
        )
        await session.commit()
        await session.refresh(row)
        _invalidate_caches(tenant.id)
    return row


@router.delete("/triggers/{trigger_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_trigger(
    trigger_id: uuid.UUID,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Удалить триггер-фразу (tenant_admin+)."""
    row = await _load_trigger(session, tenant.id, trigger_id)
    phrase = row.phrase
    await session.delete(row)
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="emergency.trigger_delete", target_type="emergency_trigger",
        target_id=str(trigger_id), payload={"phrase": phrase},
    )
    await session.commit()
    _invalidate_caches(tenant.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ─── Trigger log ──────────────────────────────────────────────────────────


class TriggerLogOut(BaseModel):
    id: uuid.UUID
    chat_id: uuid.UUID
    topic_id: uuid.UUID
    external_user_id: int
    matched_phrase: str
    status: str
    skipped_reason: str | None
    ts: datetime
    model_config = {"from_attributes": True}


@router.get("/log", response_model=list[TriggerLogOut])
async def list_trigger_log(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    limit: int = 100,
    offset: int = 0,
):
    rows = (await session.execute(
        select(TriggerLog).where(TriggerLog.tenant_id == tenant.id)
        .order_by(TriggerLog.ts.desc())
        .limit(limit).offset(offset)
    )).scalars().all()
    return rows


# ─── Test endpoint ────────────────────────────────────────────────────────


class TestMatchRequest(BaseModel):
    text: str = Field(min_length=1)


class TestMatchTopic(BaseModel):
    topic_id: uuid.UUID
    topic_name: str
    matched_phrase: str
    priority: int


class TestMatchResponse(BaseModel):
    matched: list[TestMatchTopic]


@router.post("/test/match", response_model=TestMatchResponse)
async def test_match(
    payload: TestMatchRequest,
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Прогон триггеров без отправки в чат — для проверки конфигурации."""
    rows = (await session.execute(
        select(Topic).where(Topic.tenant_id == tenant.id, Topic.active.is_(True))
        .options(selectinload(Topic.triggers))
    )).scalars().all()
    norm = payload.text.lower()
    matched: list[TestMatchTopic] = []
    for t in rows:
        for tr in t.triggers:
            if not tr.active or tr.match_mode != MatchMode.substring:
                continue
            if tr.phrase in norm:
                matched.append(TestMatchTopic(
                    topic_id=t.id, topic_name=t.name,
                    matched_phrase=tr.phrase, priority=t.priority,
                ))
                break
    matched.sort(key=lambda m: -m.priority)
    return TestMatchResponse(matched=matched)
