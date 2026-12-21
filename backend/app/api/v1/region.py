"""REST API гео-реестра, групп чатов, списков и антискам-инцидентов."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.api.v1.deps import OperatorDep, RedisDep, SessionDep, TenantDep, ViewerDep
from app.crypto import decrypt
from app.db.models.core import Bot, BotStatus, Chat
from app.db.models.region import (
    ChatGroup,
    ChatGroupLink,
    JoinBlacklist,
    JoinRequest,
    JoinSpamIncident,
    RegionalWhitelist,
    UkRepresentative,
)
from app.services.audit_service import write_audit
from app.services.joinspam import (
    DEFAULT_CHATS_THRESHOLD,
    DEFAULT_WINDOW_MINUTES,
    invalidate_trust_cache,
    resolve_incident,
)
from app.services.job_lock import JobLockBusy
from app.services.moderation_exempt import invalidate_ukrep_cache

router = APIRouter(prefix="/region", tags=["region"])

DEFAULT_WHITELIST_LIMIT = 5000


# ─── Schemas ──────────────────────────────────────────────────────────────


class GeoFacetsOut(BaseModel):
    cities: list[str]
    municipalities: list[str]
    districts: list[str]
    uk_names: list[str]
    groups: list["GroupOut"]


class GroupOut(BaseModel):
    id: uuid.UUID
    name: str
    model_config = {"from_attributes": True}


class ChatGeoUpdate(BaseModel):
    geo_city: str | None = Field(None, max_length=128)
    geo_municipality: str | None = Field(None, max_length=128)
    geo_district: str | None = Field(None, max_length=128)
    geo_address: str | None = Field(None, max_length=255)
    geo_uk_name: str | None = Field(None, max_length=255)
    # Полный список групп чата (заменяет текущие). Имена создают группу,
    # если её ещё нет.
    groups: list[str] = []


class RegistryImportIn(BaseModel):
    """Импорт реестра чатов (ГИС ЖКХ → CSV).

    Обязательная колонка — `title` (точное название чата в MAX, по нему
    матчим). Остальные: city, municipality, district, address, uk_name, group.
    Первая строка — заголовок. Разделитель — запятая или точка с запятой.
    """
    csv_text: str = Field(min_length=1)


class RegistryImportOut(BaseModel):
    matched: int
    unmatched: list[str]
    errors: list[str]


class WhitelistOut(BaseModel):
    id: uuid.UUID
    external_user_id: int
    full_name: str | None
    phone: str | None
    role_title: str | None
    note: str | None
    created_at: datetime
    model_config = {"from_attributes": True}


class WhitelistCreate(BaseModel):
    external_user_id: int
    full_name: str | None = None
    phone: str | None = None
    role_title: str | None = None
    note: str | None = None


class BlacklistOut(BaseModel):
    id: uuid.UUID
    external_user_id: int
    user_name: str | None
    reason: str | None
    created_at: datetime
    model_config = {"from_attributes": True}


class BlacklistCreate(BaseModel):
    external_user_id: int
    user_name: str | None = None
    reason: str | None = None


class IncidentOut(BaseModel):
    id: uuid.UUID
    external_user_id: int
    user_name: str | None
    subject_kind: str = "added_user"
    inviter_id: int | None = None
    chat_ids: list
    chats_count: int
    window_minutes: int
    status: str
    action_taken: str | None
    resolved_at: datetime | None
    created_at: datetime
    model_config = {"from_attributes": True}


class IncidentResolveIn(BaseModel):
    action: str = Field(..., pattern="^(kicked|blacklisted|dismissed)$")
    note: str | None = None


class KickResultOut(BaseModel):
    incident_id: uuid.UUID
    kicked_from: int
    failed: list[int]


# ─── Geo facets & chat geo ────────────────────────────────────────────────


@router.get("/geo-facets", response_model=GeoFacetsOut)
async def geo_facets(_: ViewerDep, tenant: TenantDep, session: SessionDep):
    """Фасеты для конструктора сегмента: distinct geo-значения + группы."""

    async def _distinct(col):
        rows = (await session.execute(
            select(col).where(
                Chat.tenant_id == tenant.id, col.is_not(None)
            ).distinct()
        )).scalars().all()
        return sorted(v for v in rows if v)

    groups = (await session.execute(
        select(ChatGroup).where(ChatGroup.tenant_id == tenant.id).order_by(ChatGroup.name)
    )).scalars().all()
    return GeoFacetsOut(
        cities=await _distinct(Chat.geo_city),
        municipalities=await _distinct(Chat.geo_municipality),
        districts=await _distinct(Chat.geo_district),
        uk_names=await _distinct(Chat.geo_uk_name),
        groups=list(groups),
    )


@router.put("/chats/{chat_id}/geo")
async def update_chat_geo(
    chat_id: uuid.UUID,
    payload: ChatGeoUpdate,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    chat = (await session.execute(select(Chat).where(
        Chat.id == chat_id, Chat.tenant_id == tenant.id
    ))).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")

    for field in ("geo_city", "geo_municipality", "geo_district", "geo_address", "geo_uk_name"):
        setattr(chat, field, getattr(payload, field) or None)

    # Группы: заменяем состав целиком. Несуществующие имена создаём —
    # self-service для операторов Службы без отдельного CRUD групп.
    await session.execute(delete(ChatGroupLink).where(ChatGroupLink.chat_id == chat.id))
    existing = (await session.execute(
        select(ChatGroup).where(ChatGroup.tenant_id == tenant.id)
    )).scalars().all()
    by_name = {g.name: g for g in existing}
    for name in dict.fromkeys(payload.groups):
        name = name.strip()
        if not name:
            continue
        group = by_name.get(name)
        if group is None:
            group = ChatGroup(tenant_id=tenant.id, name=name)
            session.add(group)
            await session.flush()
            by_name[name] = group
        session.add(ChatGroupLink(chat_id=chat.id, group_id=group.id))

    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="chat.geo_update", target_type="chat", target_id=str(chat.id),
        payload={
            "geo_city": payload.geo_city,
            "geo_municipality": payload.geo_municipality,
            "geo_district": payload.geo_district,
            "geo_uk_name": payload.geo_uk_name,
            "groups": payload.groups,
        },
    )
    await session.commit()
    return {"ok": True, "chat_id": str(chat.id)}


@router.post("/registry/import", response_model=RegistryImportOut)
async def import_registry(
    payload: RegistryImportIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Импорт реестра заказчика: geo-разметка чатов по точному совпадению title."""
    try:
        sample = payload.csv_text[:1024]
        dialect = csv.Sniffer().sniff(sample, delimiters=",;")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(payload.csv_text), dialect=dialect)
    if reader.fieldnames is None or "title" not in {f.strip().lower() for f in reader.fieldnames}:
        raise HTTPException(
            status_code=400,
            detail="В CSV нужна колонка 'title' (точное название чата в MAX)",
        )

    chats = (await session.execute(select(Chat).where(
        Chat.tenant_id == tenant.id, Chat.title.is_not(None)
    ))).scalars().all()
    # Дубли title у разных чатов: молча затереть одним из них нельзя —
    # geo-разметка уйдёт не тому чату. Такие title считаем неоднозначными
    # и отдаём ошибкой по строке CSV.
    by_title: dict[str, Chat] = {}
    ambiguous_titles: set[str] = set()
    for c in chats:
        key = c.title.strip().lower()
        if key in by_title:
            ambiguous_titles.add(key)
        else:
            by_title[key] = c
    for key in ambiguous_titles:
        by_title.pop(key, None)

    existing_groups = (await session.execute(
        select(ChatGroup).where(ChatGroup.tenant_id == tenant.id)
    )).scalars().all()
    groups_by_name = {g.name: g for g in existing_groups}

    matched = 0
    unmatched: list[str] = []
    errors: list[str] = []
    for i, row in enumerate(reader, start=2):
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        title = norm.get("title", "")
        if not title:
            errors.append(f"Строка {i}: пустой title")
            continue
        title_key = title.lower()
        if title_key in ambiguous_titles:
            errors.append(
                f"Строка {i}: title '{title}' неоднозначен — "
                "несколько чатов с таким названием"
            )
            continue
        chat = by_title.get(title_key)
        if chat is None:
            unmatched.append(title)
            continue
        chat.geo_city = norm.get("city") or None
        chat.geo_municipality = norm.get("municipality") or None
        chat.geo_district = norm.get("district") or None
        chat.geo_address = norm.get("address") or None
        chat.geo_uk_name = norm.get("uk_name") or None
        group_name = norm.get("group")
        if group_name:
            group = groups_by_name.get(group_name)
            if group is None:
                group = ChatGroup(tenant_id=tenant.id, name=group_name)
                session.add(group)
                await session.flush()
                groups_by_name[group_name] = group
            has_link = (await session.execute(select(ChatGroupLink).where(
                ChatGroupLink.chat_id == chat.id,
                ChatGroupLink.group_id == group.id,
            ))).scalar_one_or_none()
            if has_link is None:
                session.add(ChatGroupLink(chat_id=chat.id, group_id=group.id))
        matched += 1

    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="geo.import", target_type="tenant", target_id=str(tenant.id),
        payload={"matched": matched, "unmatched_count": len(unmatched), "errors_count": len(errors)},
    )
    await session.commit()
    return RegistryImportOut(matched=matched, unmatched=unmatched, errors=errors)


# ─── Regional whitelist ───────────────────────────────────────────────────


@router.get("/whitelist", response_model=list[WhitelistOut])
async def list_whitelist(_: ViewerDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(select(RegionalWhitelist).where(
        RegionalWhitelist.tenant_id == tenant.id
    ).order_by(RegionalWhitelist.created_at.desc()))).scalars().all()
    return rows


@router.post("/whitelist", response_model=WhitelistOut, status_code=status.HTTP_201_CREATED)
async def create_whitelist(
    payload: WhitelistCreate,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    dup = (await session.execute(select(RegionalWhitelist).where(
        RegionalWhitelist.tenant_id == tenant.id,
        RegionalWhitelist.external_user_id == payload.external_user_id,
    ))).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=409, detail="Пользователь уже в whitelist")

    try:
        limit = int((tenant.settings or {}).get("whitelist_limit", DEFAULT_WHITELIST_LIMIT))
    except (TypeError, ValueError):
        limit = DEFAULT_WHITELIST_LIMIT
    count = (await session.execute(select(func.count()).select_from(
        select(RegionalWhitelist.id).where(RegionalWhitelist.tenant_id == tenant.id).subquery()
    ))).scalar_one()
    if count >= limit:
        raise HTTPException(
            status_code=409,
            detail=f"Достигнут лимит whitelist ({limit}) — поднимите в настройках тенанта",
        )

    row = RegionalWhitelist(
        tenant_id=tenant.id,
        external_user_id=payload.external_user_id,
        full_name=payload.full_name,
        phone=payload.phone,
        role_title=payload.role_title,
        note=payload.note,
        added_by=actor.user_id,
    )
    session.add(row)
    await session.flush()
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="whitelist_member.create", target_type="regional_whitelist", target_id=str(row.id),
        payload={"external_user_id": payload.external_user_id, "full_name": payload.full_name},
    )
    await session.commit()
    await invalidate_trust_cache(redis, tenant.id, "wl")
    return row


@router.delete("/whitelist/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_whitelist(
    entry_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    row = (await session.execute(select(RegionalWhitelist).where(
        RegionalWhitelist.id == entry_id,
        RegionalWhitelist.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Entry not found")
    ext_id = row.external_user_id
    await session.delete(row)
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="whitelist_member.delete", target_type="regional_whitelist", target_id=str(entry_id),
        payload={"external_user_id": ext_id},
    )
    await session.commit()
    await invalidate_trust_cache(redis, tenant.id, "wl")


# ─── Join blacklist ───────────────────────────────────────────────────────


@router.get("/blacklist", response_model=list[BlacklistOut])
async def list_blacklist(_: ViewerDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(select(JoinBlacklist).where(
        JoinBlacklist.tenant_id == tenant.id
    ).order_by(JoinBlacklist.created_at.desc()))).scalars().all()
    return rows


@router.post("/blacklist", response_model=BlacklistOut, status_code=status.HTTP_201_CREATED)
async def create_blacklist(
    payload: BlacklistCreate,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    dup = (await session.execute(select(JoinBlacklist).where(
        JoinBlacklist.tenant_id == tenant.id,
        JoinBlacklist.external_user_id == payload.external_user_id,
    ))).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=409, detail="Пользователь уже в blacklist")
    row = JoinBlacklist(
        tenant_id=tenant.id,
        external_user_id=payload.external_user_id,
        user_name=payload.user_name,
        reason=payload.reason,
        added_by=actor.user_id,
    )
    session.add(row)
    await session.flush()
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="joinspam.blacklist_add", target_type="join_blacklist", target_id=str(row.id),
        payload={"external_user_id": payload.external_user_id, "reason": payload.reason},
    )
    await session.commit()
    await invalidate_trust_cache(redis, tenant.id, "bl")
    return row


@router.delete("/blacklist/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_blacklist(
    entry_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(select(JoinBlacklist).where(
        JoinBlacklist.id == entry_id,
        JoinBlacklist.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Entry not found")
    ext_id = row.external_user_id
    await session.delete(row)
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="joinspam.blacklist_remove", target_type="join_blacklist", target_id=str(entry_id),
        payload={"external_user_id": ext_id},
    )
    await session.commit()
    await invalidate_trust_cache(redis, tenant.id, "bl")


# ─── Join-spam incidents ──────────────────────────────────────────────────


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@router.get("/joinspam/incidents", response_model=list[IncidentOut])
async def list_incidents(
    _: ViewerDep,
    tenant: TenantDep,
    session: SessionDep,
    status_filter: str | None = Query(None, alias="status"),
):
    q = select(JoinSpamIncident).where(JoinSpamIncident.tenant_id == tenant.id)
    if status_filter:
        if status_filter not in ("open", "resolved", "dismissed"):
            raise HTTPException(status_code=400, detail="Invalid status filter")
        q = q.where(JoinSpamIncident.status == status_filter)
    rows = (await session.execute(
        q.order_by(JoinSpamIncident.created_at.desc()).limit(500)
    )).scalars().all()

    # В снимке окна title заполняется только у текущего чата события —
    # у остальных его нет. Подтягиваем названия из реестра чатов, чтобы
    # оператор видел чаты инцидента, а не голые external_chat_id.
    ext_ids: set[int] = set()
    for inc in rows:
        for c in inc.chat_ids or []:
            try:
                ext_ids.add(int(c.get("external_chat_id")))
            except (TypeError, ValueError):
                continue
    titles_by_ext: dict[int, str] = {}
    if ext_ids:
        chat_rows = (await session.execute(select(Chat.external_chat_id, Chat.title).where(
            Chat.tenant_id == tenant.id,
            Chat.external_chat_id.in_(ext_ids),
        ))).all()
        titles_by_ext = {int(ext): title for ext, title in chat_rows if title}

    out: list[IncidentOut] = []
    for inc in rows:
        item = IncidentOut.model_validate(inc)
        item.chat_ids = [
            {
                **c,
                "title": c.get("title") or titles_by_ext.get(_as_int(c.get("external_chat_id"))),
            }
            for c in inc.chat_ids or []
        ]
        out.append(item)
    return out


@router.post("/joinspam/incidents/{incident_id}/resolve", response_model=IncidentOut)
async def resolve(
    incident_id: uuid.UUID,
    payload: IncidentResolveIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    incident = await resolve_incident(
        incident_id=incident_id, tenant_id=tenant.id,
        actor_user_id=actor.user_id, action=payload.action, note=payload.note,
        redis=redis,
    )
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    return incident


@router.post("/joinspam/incidents/{incident_id}/kick", response_model=KickResultOut)
async def kick_incident_user(
    incident_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Удалить пользователя инцидента из всех чатов снимка (best-effort).

    Каждый чат обслуживается своим ботом — kick выполняется его токеном.
    Ошибки по отдельным чатам не валят запрос: возвращаем список неудач.
    Инцидент закрывается действием `kicked` независимо от частичных ошибок
    (оператор видит failed и может повторить).
    """
    incident = (await session.execute(select(JoinSpamIncident).where(
        JoinSpamIncident.id == incident_id,
        JoinSpamIncident.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    if incident.status != "open":
        raise HTTPException(status_code=409, detail="Incident is not open")

    ext_ids = [c["external_chat_id"] for c in (incident.chat_ids or []) if c.get("external_chat_id")]
    chats = (await session.execute(select(Chat).where(
        Chat.tenant_id == tenant.id,
        Chat.external_chat_id.in_(ext_ids),
    ))).scalars().all()
    by_ext = {c.external_chat_id: c for c in chats}

    bots = (await session.execute(select(Bot).where(
        Bot.tenant_id == tenant.id, Bot.status == BotStatus.active
    ))).scalars().all()
    tokens = {b.id: decrypt(b.token_encrypted) for b in bots if b.token_encrypted}

    from app.services.max_factory import make_max_bot
    kicked_from = 0
    failed: list[int] = []
    clients: dict[uuid.UUID, object] = {}
    try:
        for ext_id in ext_ids:
            chat = by_ext.get(ext_id)
            token = tokens.get(chat.bot_id) if chat else None
            if token is None:
                failed.append(ext_id)
                continue
            client = clients.get(chat.bot_id)
            if client is None:
                client = make_max_bot(token)
                clients[chat.bot_id] = client
            try:
                await client.kick_chat_member(ext_id, incident.external_user_id, block=False)
                kicked_from += 1
            except Exception:
                failed.append(ext_id)
    finally:
        for client in clients.values():
            try:
                await client.close_session()
            except Exception:
                pass

    incident = await resolve_incident(
        incident_id=incident_id, tenant_id=tenant.id,
        actor_user_id=actor.user_id, action="kicked",
        note=f"Удалён из {kicked_from} чатов, ошибок: {len(failed)}",
    )
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="joinspam.kick_executed", target_type="join_spam_incident",
        target_id=str(incident_id),
        payload={
            "external_user_id": incident.external_user_id if incident else None,
            "kicked_from": kicked_from, "failed": failed,
        },
    )
    await session.commit()
    return KickResultOut(incident_id=incident_id, kicked_from=kicked_from, failed=failed)


# ── Массовое удаление участников по списку ────────────────────────────────
# Ручной антискам-инструмент оператора поверх автодетектора joinspam.

from app.services import members_removal
from app.api.v1.broadcasts import SegmentFilter


class MembersTargetIn(BaseModel):
    kind: str = Field(pattern="^(all_active|segment|chat_ids)$")
    segment: SegmentFilter | None = None
    chat_ids: list[uuid.UUID] = []


class MembersRemoveIn(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=50)
    block: bool = False
    target: MembersTargetIn


class MembersPreviewIn(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=50)
    target: MembersTargetIn


class MembersPreviewOut(BaseModel):
    chats_total: int
    pairs: int
    max_pairs: int


class MembersRemoveJobOut(BaseModel):
    job_id: uuid.UUID
    total_pairs: int
    chats_total: int


def _target_dict(target: MembersTargetIn) -> dict:
    return {
        "kind": target.kind,
        "segment": target.segment.model_dump() if target.segment else None,
        "chat_ids": list(target.chat_ids),
    }


@router.post("/members/remove/preview", response_model=MembersPreviewOut)
async def members_remove_preview(
    payload: MembersPreviewIn,
    _: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Предпросмотр: сколько чатов и пар чат×пользователь получится."""
    chats = await members_removal.resolve_target_chats(
        session, tenant_id=tenant.id, target=_target_dict(payload.target)
    )
    return MembersPreviewOut(
        chats_total=len(chats),
        pairs=len(chats) * len(payload.user_ids),
        max_pairs=members_removal.MAX_PAIRS,
    )


@router.post("/members/remove", response_model=MembersRemoveJobOut)
async def members_remove(
    payload: MembersRemoveIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Запустить фоновое удаление списка пользователей из чатов.

    block=True — ban (запрет возврата); ban не снимается через MAX API,
    только клиентом MAX админом чата. Возвращает job для polling статуса.
    Пока job не завершился, повторный запуск по тенанту — 409.
    """
    try:
        meta = await members_removal.start_removal(
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            user_ids=payload.user_ids,
            block=payload.block,
            target=_target_dict(payload.target),
        )
    except JobLockBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return MembersRemoveJobOut(
        job_id=meta["job_id"], total_pairs=meta["total_pairs"],
        chats_total=meta["chats_total"],
    )


@router.get("/members/remove/{job_id}")
async def members_remove_status(
    job_id: uuid.UUID,
    _: ViewerDep,
    tenant: TenantDep,
):
    """Статус фонового удаления (прогресс/итог, job живёт в Redis 24 ч)."""
    meta = await members_removal.get_removal_job(tenant_id=tenant.id, job_id=job_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Job не найден или истёк")
    return meta


# ── Представители УК ──────────────────────────────────────────────────────
# Реестр сотрудников УК, которых бот автоматически
# добавляет (и назначает админом) во все чаты их УК. Привязка чатов к УК —
# через Chat.geo_uk_name (импорт реестра заказчика или ручная разметка).

from app.services import uk_representatives as ukrep


class UkRepOut(BaseModel):
    id: uuid.UUID
    uk_name: str
    external_user_id: int
    full_name: str | None
    make_admin: bool
    is_active: bool
    note: str | None
    created_at: datetime
    model_config = {"from_attributes": True}


class UkRepCreate(BaseModel):
    uk_name: str = Field(min_length=1, max_length=255)
    external_user_id: int
    full_name: str | None = None
    make_admin: bool = True
    note: str | None = None


class UkRepUpdate(BaseModel):
    uk_name: str | None = Field(None, min_length=1, max_length=255)
    full_name: str | None = None
    make_admin: bool | None = None
    is_active: bool | None = None
    note: str | None = None


class UkRepImportIn(BaseModel):
    """Импорт реестра представителей (CSV).

    Обязательные колонки: `uk_name` (точно как geo_uk_name чатов) и
    `user_id` (ID пользователя MAX). Опционально: `full_name`, `make_admin`
    (0/1). mode=merge — добавить/обновить; mode=replace — дополнительно
    деактивировать представителей этих УК, которых нет в файле.
    """
    csv_text: str = Field(min_length=1)
    mode: str = Field(default="merge", pattern="^(merge|replace)$")


class UkRepImportOut(BaseModel):
    created: int
    updated: int
    deactivated: int
    skipped_duplicates: int = 0
    errors: list[str]


class UkRepSyncIn(BaseModel):
    uk_names: list[str] | None = None
    remove_deactivated: bool = True


@router.get("/uk-representatives", response_model=list[UkRepOut])
async def list_uk_representatives(
    _: ViewerDep,
    tenant: TenantDep,
    session: SessionDep,
    uk_name: str | None = Query(None),
    active: bool | None = Query(None),
):
    q = select(UkRepresentative).where(UkRepresentative.tenant_id == tenant.id)
    if uk_name:
        q = q.where(UkRepresentative.uk_name == uk_name)
    if active is not None:
        q = q.where(UkRepresentative.is_active.is_(active))
    q = q.order_by(UkRepresentative.uk_name, UkRepresentative.full_name)
    return (await session.execute(q)).scalars().all()


@router.post("/uk-representatives", response_model=UkRepOut, status_code=status.HTTP_201_CREATED)
async def create_uk_representative(
    payload: UkRepCreate,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    dup = (await session.execute(select(UkRepresentative).where(
        UkRepresentative.tenant_id == tenant.id,
        UkRepresentative.uk_name == payload.uk_name,
        UkRepresentative.external_user_id == payload.external_user_id,
    ))).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=409, detail="Такой представитель уже есть у этой УК")

    row = UkRepresentative(
        tenant_id=tenant.id,
        uk_name=payload.uk_name.strip(),
        external_user_id=payload.external_user_id,
        full_name=(payload.full_name or "").strip() or None,
        make_admin=payload.make_admin,
        note=payload.note,
        added_by=actor.user_id,
    )
    session.add(row)
    await session.flush()
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="ukrep.create", target_type="uk_representative", target_id=str(row.id),
        payload={"uk_name": row.uk_name, "external_user_id": row.external_user_id},
    )
    await session.commit()
    await invalidate_ukrep_cache(redis, tenant.id)
    return row


@router.patch("/uk-representatives/{rep_id}", response_model=UkRepOut)
async def update_uk_representative(
    rep_id: uuid.UUID,
    payload: UkRepUpdate,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    row = (await session.execute(select(UkRepresentative).where(
        UkRepresentative.id == rep_id,
        UkRepresentative.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Representative not found")

    changed = payload.model_dump(exclude_unset=True)
    for field, value in changed.items():
        if isinstance(value, str):
            value = value.strip()
            if field == "full_name" and not value:
                value = None
        setattr(row, field, value)

    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="ukrep.update", target_type="uk_representative", target_id=str(row.id),
        payload={"changed": changed},
    )
    try:
        await session.commit()
    except IntegrityError:
        # Смена user_id на уже занятого в этой УК нарушает
        # uq_ukrep_tenant_uk_user — это конфликт, а не 500.
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="Такой представитель уже есть у этой УК",
        )
    await invalidate_ukrep_cache(redis, tenant.id)
    return row


@router.delete("/uk-representatives/{rep_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_uk_representative(
    rep_id: uuid.UUID,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    row = (await session.execute(select(UkRepresentative).where(
        UkRepresentative.id == rep_id,
        UkRepresentative.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Representative not found")
    await session.delete(row)
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="ukrep.delete", target_type="uk_representative", target_id=str(rep_id),
        payload={"uk_name": row.uk_name, "external_user_id": row.external_user_id},
    )
    await session.commit()
    await invalidate_ukrep_cache(redis, tenant.id)


@router.post("/uk-representatives/import", response_model=UkRepImportOut)
async def import_uk_representatives(
    payload: UkRepImportIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
    redis: RedisDep,
):
    """Импорт реестра представителей УК из CSV (образец — Excel ГИС ЖКХ → CSV)."""
    try:
        sample = payload.csv_text[:1024]
        dialect = csv.Sniffer().sniff(sample, delimiters=",;")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(payload.csv_text), dialect=dialect)
    if reader.fieldnames is None:
        raise HTTPException(status_code=400, detail="Пустой CSV")
    headers = {f.strip().lower() for f in reader.fieldnames}
    if not {"uk_name", "user_id"} <= headers:
        raise HTTPException(
            status_code=400,
            detail="В CSV нужны колонки 'uk_name' и 'user_id' (ID пользователя MAX)",
        )

    existing = (await session.execute(select(UkRepresentative).where(
        UkRepresentative.tenant_id == tenant.id
    ))).scalars().all()
    by_key = {(r.uk_name, r.external_user_id): r for r in existing}

    created = updated = 0
    skipped_duplicates = 0
    errors: list[str] = []
    seen_keys: set[tuple[str, int]] = set()
    seen_uks: set[str] = set()
    for i, row in enumerate(reader, start=2):
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        uk_name = norm.get("uk_name", "")
        user_raw = norm.get("user_id", "")
        if not uk_name or not user_raw:
            errors.append(f"Строка {i}: пустой uk_name или user_id")
            continue
        try:
            user_id = int(user_raw)
        except ValueError:
            errors.append(f"Строка {i}: user_id не число ({user_raw!r})")
            continue
        make_admin = norm.get("make_admin", "1") not in ("0", "false", "нет", "")
        key = (uk_name, user_id)
        if key in seen_keys:
            # Повтор пары (uk_name, user_id) в файле: второй INSERT упал бы
            # IntegrityError'ом на uq_ukrep_tenant_uk_user — пропускаем.
            skipped_duplicates += 1
            continue
        seen_keys.add(key)
        seen_uks.add(uk_name)
        row_existing = by_key.get(key)
        if row_existing is not None:
            row_existing.is_active = True
            row_existing.make_admin = make_admin
            full_name = norm.get("full_name") or None
            if full_name:
                row_existing.full_name = full_name
            updated += 1
        else:
            session.add(UkRepresentative(
                tenant_id=tenant.id,
                uk_name=uk_name,
                external_user_id=user_id,
                full_name=norm.get("full_name") or None,
                make_admin=make_admin,
                is_active=True,
                added_by=actor.user_id,
            ))
            created += 1

    deactivated = 0
    if payload.mode == "replace":
        # Деактивируем представителей импортированных УК, которых нет в файле.
        for r in existing:
            if r.uk_name in seen_uks and (r.uk_name, r.external_user_id) not in seen_keys and r.is_active:
                r.is_active = False
                deactivated += 1

    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="ukrep.import", target_type="tenant", target_id=str(tenant.id),
        payload={
            "mode": payload.mode, "created": created, "updated": updated,
            "deactivated": deactivated, "skipped_duplicates": skipped_duplicates,
            "errors_count": len(errors),
        },
    )
    await session.commit()
    await invalidate_ukrep_cache(redis, tenant.id)
    return UkRepImportOut(
        created=created, updated=updated, deactivated=deactivated,
        skipped_duplicates=skipped_duplicates, errors=errors,
    )


@router.post("/uk-representatives/sync")
async def sync_uk_representatives(
    payload: UkRepSyncIn,
    actor: OperatorDep,
    tenant: TenantDep,
):
    """Запустить фоновую синхронизацию: добавить активных представителей
    в чаты их УК (+ назначить админами), вычистить убывших.
    Повторный запуск, пока идёт предыдущий, — 409."""
    try:
        meta = await ukrep.start_sync(
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            uk_names=payload.uk_names or None,
            remove_deactivated=payload.remove_deactivated,
        )
    except JobLockBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return meta


@router.get("/uk-representatives/sync/{job_id}")
async def sync_uk_representatives_status(
    job_id: uuid.UUID,
    _: ViewerDep,
    tenant: TenantDep,
):
    meta = await ukrep.get_sync_job(tenant_id=tenant.id, job_id=job_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Job не найден или истёк")
    return meta


# ── Массовое назначение/снятие админ-прав ─────────────────────────────────
# Разовая операция по сегменту чатов с выбором
# набора прав (пресеты uk_admin/moderator или произвольный список).

from app.services import admins_promotion


class AdminsPermissionsOut(BaseModel):
    permissions: dict[str, str]
    presets: dict[str, dict]


class AdminsPromoteIn(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=admins_promotion.MAX_USERS)
    # Пресет ("uk_admin"/"moderator") или произвольный список ключей прав.
    preset: str | None = None
    permissions: list[str] | None = None
    revoke: bool = False
    target: MembersTargetIn


class AdminsJobOut(BaseModel):
    job_id: uuid.UUID
    total_pairs: int
    chats_total: int


@router.get("/admins/permissions", response_model=AdminsPermissionsOut)
async def admins_permissions(_: ViewerDep):
    """Справочник доступных прав и пресетов для UI."""
    return AdminsPermissionsOut(
        permissions=admins_promotion.AVAILABLE_PERMISSIONS,
        presets=admins_promotion.PERMISSION_PRESETS,
    )


@router.post("/admins/promote", response_model=AdminsJobOut)
async def admins_promote(
    payload: AdminsPromoteIn,
    actor: OperatorDep,
    tenant: TenantDep,
):
    """Массово назначить админ-права (или снять, revoke=True) в чатах сегмента.

    Права: preset ИЛИ явный permissions. revoke=True — снять права админа,
    набор прав не нужен. Снятие/выдача идёт токеном бота каждого чата.
    Повторный запуск, пока идёт предыдущий, — 409.
    """
    if payload.revoke:
        permissions: list[str] = []
    elif payload.preset:
        preset = admins_promotion.PERMISSION_PRESETS.get(payload.preset)
        if preset is None:
            raise HTTPException(
                status_code=400,
                detail=f"Неизвестный пресет '{payload.preset}'. "
                       f"Доступные: {', '.join(admins_promotion.PERMISSION_PRESETS)}",
            )
        permissions = list(preset["permissions"])
    elif payload.permissions:
        permissions = payload.permissions
    else:
        raise HTTPException(status_code=400, detail="Укажите preset или permissions")

    try:
        meta = await admins_promotion.start_promotion(
            tenant_id=tenant.id,
            actor_user_id=actor.user_id,
            user_ids=payload.user_ids,
            permissions=permissions,
            target=_target_dict(payload.target),
            revoke=payload.revoke,
        )
    except JobLockBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return AdminsJobOut(
        job_id=meta["job_id"], total_pairs=meta["total_pairs"],
        chats_total=meta["chats_total"],
    )


@router.get("/admins/jobs/{job_id}")
async def admins_job_status(
    job_id: uuid.UUID,
    _: ViewerDep,
    tenant: TenantDep,
):
    meta = await admins_promotion.get_promotion_job(tenant_id=tenant.id, job_id=job_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="Job не найден или истёк")
    return meta


# ── Заявки жителей на вступление в чат дома ───────────────────────────────
# Житель подаёт заявку в личке бота (ФИО → основание → адрес), оператор
# одобряет (бот добавляет в выбранный чат) или отклоняет; решение — в ЛС.

from app.services.bot_messenger import send_bot_text


class JoinRequestOut(BaseModel):
    id: uuid.UUID
    external_user_id: int
    account_name: str | None
    full_name: str
    reason: str
    address: str
    matched_chat_id: uuid.UUID | None
    matched_chat_title: str | None = None
    status: str
    decision_note: str | None
    decided_at: datetime | None
    created_at: datetime
    model_config = {"from_attributes": True}


class JoinRequestDecisionIn(BaseModel):
    note: str | None = Field(None, max_length=1000)


class JoinRequestApproveIn(JoinRequestDecisionIn):
    # Куда добавить: по умолчанию — подобранный ботом чат, можно переопределить.
    chat_id: uuid.UUID | None = None


async def _joinreq_out(session, req: JoinRequest) -> JoinRequestOut:
    out = JoinRequestOut.model_validate(req)
    if req.matched_chat_id is not None:
        chat = (await session.execute(
            select(Chat).where(Chat.id == req.matched_chat_id)
        )).scalar_one_or_none()
        out.matched_chat_title = chat.title if chat else None
    return out


@router.get("/join-requests", response_model=list[JoinRequestOut])
async def list_join_requests(
    _: ViewerDep,
    tenant: TenantDep,
    session: SessionDep,
    status_filter: str | None = Query("pending", alias="status"),
    limit: int = Query(100, ge=1, le=500),
):
    q = select(JoinRequest).where(JoinRequest.tenant_id == tenant.id)
    if status_filter and status_filter != "all":
        if status_filter not in ("pending", "approved", "rejected"):
            raise HTTPException(status_code=400, detail="Invalid status filter")
        q = q.where(JoinRequest.status == status_filter)
    rows = (await session.execute(
        q.order_by(JoinRequest.created_at.desc()).limit(limit)
    )).scalars().all()
    return [await _joinreq_out(session, r) for r in rows]


@router.post("/join-requests/{request_id}/approve", response_model=JoinRequestOut)
async def approve_join_request(
    request_id: uuid.UUID,
    payload: JoinRequestApproveIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Одобрить: бот добавляет жителя в выбранный чат (AddMembersChat)."""
    req = (await session.execute(select(JoinRequest).where(
        JoinRequest.id == request_id,
        JoinRequest.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if req is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    if req.status != "pending":
        raise HTTPException(status_code=409, detail=f"Заявка уже в статусе '{req.status}'")

    chat_id = payload.chat_id or req.matched_chat_id
    if chat_id is None:
        raise HTTPException(
            status_code=400,
            detail="Чат не подобран автоматически — выберите чат явно (chat_id)",
        )
    chat = (await session.execute(select(Chat).where(
        Chat.id == chat_id, Chat.tenant_id == tenant.id
    ))).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Чат не найден")

    # Добавляем пользователя токеном бота этого чата.
    bot = (await session.execute(select(Bot).where(
        Bot.id == chat.bot_id, Bot.status == BotStatus.active
    ))).scalar_one_or_none()
    if bot is None or not bot.token_encrypted:
        raise HTTPException(status_code=409, detail="У чата нет активного бота")

    from maxapi.methods.add_members_chat import AddMembersChat
    from app.services.max_factory import make_max_bot
    client = make_max_bot(decrypt(bot.token_encrypted))
    try:
        await AddMembersChat(
            bot=client, chat_id=chat.external_chat_id, user_ids=[req.external_user_id]
        ).fetch()
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Не удалось добавить пользователя в чат: {str(exc)[:200]}. "
                   "Проверьте права бота в чате и настройки приватности пользователя.",
        )
    finally:
        try:
            await client.close_session()
        except Exception:
            pass

    now = datetime.now(tz=req.created_at.tzinfo)
    req.status = "approved"
    req.decided_by_user_id = actor.user_id
    req.decided_at = now
    req.decision_note = payload.note
    req.matched_chat_id = chat.id
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="joinreq.approve", target_type="join_request", target_id=str(req.id),
        payload={
            "external_user_id": req.external_user_id,
            "chat_id": str(chat.id),
            "external_chat_id": chat.external_chat_id,
            "note": payload.note,
        },
    )
    await session.commit()
    await session.refresh(req)

    title = chat.title or f"чат #{chat.external_chat_id}"
    text = f"✅ Ваша заявка одобрена — вы добавлены в чат «{title}»."
    if payload.note:
        text += f"\n\nКомментарий оператора: {payload.note}"
    await send_bot_text(
        session, bot_id=req.bot_id, chat_id_ext=req.external_chat_id_dm,
        text=text, log_kind="joinreq_approve",
    )
    return await _joinreq_out(session, req)


@router.post("/join-requests/{request_id}/reject", response_model=JoinRequestOut)
async def reject_join_request(
    request_id: uuid.UUID,
    payload: JoinRequestDecisionIn,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    req = (await session.execute(select(JoinRequest).where(
        JoinRequest.id == request_id,
        JoinRequest.tenant_id == tenant.id,
    ))).scalar_one_or_none()
    if req is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    if req.status != "pending":
        raise HTTPException(status_code=409, detail=f"Заявка уже в статусе '{req.status}'")

    req.status = "rejected"
    req.decided_by_user_id = actor.user_id
    req.decided_at = datetime.now(tz=req.created_at.tzinfo)
    req.decision_note = payload.note
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="joinreq.reject", target_type="join_request", target_id=str(req.id),
        payload={"external_user_id": req.external_user_id, "note": payload.note},
    )
    await session.commit()
    await session.refresh(req)

    text = "❌ Ваша заявка на вступление в чат дома отклонена оператором."
    if payload.note:
        text += f"\n\nКомментарий оператора: {payload.note}"
    await send_bot_text(
        session, bot_id=req.bot_id, chat_id_ext=req.external_chat_id_dm,
        text=text, log_kind="joinreq_reject",
    )
    return await _joinreq_out(session, req)
