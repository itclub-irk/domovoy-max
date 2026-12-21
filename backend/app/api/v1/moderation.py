"""REST API для Модуля 1 — Moderation.

Покрытие:
- /moderation/policy        — GET, PUT
- /moderation/dictionary    — GET (list+search+pagination), POST, DELETE, import CSV, export CSV
- /moderation/violations    — GET (list+filter+pagination)
- /moderation/mutes         — GET, POST {id}/release, POST /apply, POST /kick
- /moderation/chats/{id}/members — GET (состав чата из MAX, подборщик для apply)
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.api.v1.deps import AdminDep, OperatorDep, PrincipalDep, SessionDep, TenantAdminDep, TenantDep
from app.config import settings
from app.crypto import decrypt
from app.services.audit_service import write_audit
from app.services.moderation_db import apply_manual_mute, apply_redis_mute
from app.services.mute_semantics import active_mute_clause
from app.services.unblock_service import release_mute_core
from app.services.phishing_db import (
    invalidate_phishing,
    regex_is_safe,
    validate_phishing_pattern,
)
from app.db.models.core import Bot, Chat
from app.db.models.moderation import (
    CounterPeriod,
    ModerationPolicy,
    MuteState,
    PhishingKind,
    PhishingPattern,
    PolicyScope,
    ProfanityDict,
    Violation,
    ViolationKind,
    Whitelist,
    WhitelistScope,
)
from app.moderation import normalize_text

router = APIRouter(prefix="/moderation", tags=["moderation"])


# ─── Policy ───────────────────────────────────────────────────────────────


class PolicyOut(BaseModel):
    id: uuid.UUID
    scope: PolicyScope
    chat_id: uuid.UUID | None
    period: CounterPeriod
    mute_scale: dict
    shadow_mode: bool
    active: bool
    updated_at: datetime
    model_config = {"from_attributes": True}


class PolicyUpdate(BaseModel):
    period: CounterPeriod | None = None
    mute_scale: dict | None = None
    shadow_mode: bool | None = None
    active: bool | None = None


@router.get("/policy", response_model=PolicyOut)
async def get_policy(_: AdminDep, tenant: TenantDep, session: SessionDep):
    row = (await session.execute(
        select(ModerationPolicy).where(
            ModerationPolicy.tenant_id == tenant.id,
            ModerationPolicy.scope == PolicyScope.tenant,
            ModerationPolicy.chat_id.is_(None),
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Policy not found for tenant")
    return row


@router.put("/policy", response_model=PolicyOut)
async def update_policy(
    payload: PolicyUpdate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(
        select(ModerationPolicy).where(
            ModerationPolicy.tenant_id == tenant.id,
            ModerationPolicy.scope == PolicyScope.tenant,
            ModerationPolicy.chat_id.is_(None),
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    diff: dict = {}
    if payload.period is not None and payload.period != row.period:
        diff["period"] = {"old": row.period.value if hasattr(row.period, "value") else str(row.period), "new": payload.period.value if hasattr(payload.period, "value") else str(payload.period)}
        row.period = payload.period
    if payload.mute_scale is not None and payload.mute_scale != row.mute_scale:
        diff["mute_scale"] = {"old": row.mute_scale, "new": payload.mute_scale}
        row.mute_scale = payload.mute_scale
    if payload.shadow_mode is not None and payload.shadow_mode != row.shadow_mode:
        diff["shadow_mode"] = {"old": row.shadow_mode, "new": payload.shadow_mode}
        row.shadow_mode = payload.shadow_mode
    if payload.active is not None and payload.active != row.active:
        diff["active"] = {"old": row.active, "new": payload.active}
        row.active = payload.active
    if diff:
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="policy.update", target_type="policy", target_id=str(row.id),
            payload={"changes": diff},
        )
    await session.commit()
    await session.refresh(row)
    return row


# ─── Dictionary ───────────────────────────────────────────────────────────


class DictItemOut(BaseModel):
    id: uuid.UUID
    word: str
    severity: int
    created_at: datetime
    model_config = {"from_attributes": True}


class DictItemCreate(BaseModel):
    word: str = Field(min_length=1, max_length=64)
    severity: int = Field(default=1, ge=1, le=3)


class DictBulkCreate(BaseModel):
    words: list[DictItemCreate]


class DictListResponse(BaseModel):
    items: list[DictItemOut]
    total: int
    limit: int
    offset: int


class ImportReport(BaseModel):
    imported: int
    skipped: int
    errors: list[str]


@router.get("/dictionary", response_model=DictListResponse)
async def list_dictionary(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    q: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    base = select(ProfanityDict).where(ProfanityDict.tenant_id == tenant.id)
    if q:
        base = base.where(ProfanityDict.word.ilike(f"%{q.lower()}%"))
    total = (await session.execute(
        select(func.count()).select_from(base.subquery())
    )).scalar_one()
    rows = (await session.execute(
        base.order_by(ProfanityDict.created_at.desc()).limit(limit).offset(offset)
    )).scalars().all()
    return DictListResponse(items=rows, total=total, limit=limit, offset=offset)


@router.post(
    "/dictionary",
    response_model=ImportReport,
    status_code=status.HTTP_201_CREATED,
)
async def create_dictionary_words(
    payload: DictBulkCreate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    if not payload.words:
        return ImportReport(imported=0, skipped=0, errors=[])
    normalized: dict[str, int] = {}
    errors: list[str] = []
    for item in payload.words:
        w = normalize_text(item.word)
        if len(w) < 3:
            errors.append(f"too short: {item.word!r}")
            continue
        # последний severity побеждает при дубликате внутри payload
        normalized[w] = item.severity
    if not normalized:
        return ImportReport(imported=0, skipped=0, errors=errors)
    values = [
        {"tenant_id": tenant.id, "word": w, "severity": s}
        for w, s in normalized.items()
    ]
    stmt = (
        pg_insert(ProfanityDict)
        .values(values)
        .on_conflict_do_nothing(constraint="uq_profanity_tenant_word")
    )
    result = await session.execute(stmt)
    imported = result.rowcount or 0
    skipped = len(values) - imported
    if imported:
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="dictionary.add", target_type="profanity_dict",
            payload={"imported": imported, "skipped": skipped, "source": "api"},
        )
    await session.commit()
    return ImportReport(imported=imported, skipped=skipped, errors=errors)


@router.delete("/dictionary/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_dictionary_word(
    item_id: uuid.UUID,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    target = (await session.execute(
        select(ProfanityDict).where(
            ProfanityDict.id == item_id, ProfanityDict.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="Word not found")
    word_len = len(target.word)
    severity = target.severity
    await session.execute(
        delete(ProfanityDict).where(
            ProfanityDict.id == item_id, ProfanityDict.tenant_id == tenant.id,
        )
    )
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="dictionary.remove", target_type="profanity_dict", target_id=str(item_id),
        payload={"word_len": word_len, "severity": severity},
    )
    await session.commit()


@router.post(
    "/dictionary/import",
    response_model=ImportReport,
    status_code=status.HTTP_201_CREATED,
)
async def import_dictionary_csv(
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
    file: UploadFile = File(...),
):
    try:
        raw_bytes = await file.read()
    except Exception as exc:  # pragma: no cover - сетевая беда
        raise HTTPException(status_code=400, detail=f"Не удалось прочитать файл: {exc}")

    if not raw_bytes:
        return ImportReport(imported=0, skipped=0, errors=["empty file"])
    if len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Файл слишком большой (>10 МБ)")

    raw = raw_bytes.decode("utf-8", errors="replace")
    # Нормализуем CRLF/CR → LF, чтобы csv.reader не падал
    # с "new-line character seen in unquoted field" на Windows-CSV.
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")

    errors: list[str] = []
    normalized: dict[str, int] = {}

    try:
        reader = csv.reader(io.StringIO(raw))
        for idx, row in enumerate(reader, start=1):
            if not row:
                continue
            word_raw = row[0].strip()
            severity = 1
            if len(row) >= 2 and row[1].strip():
                try:
                    severity = max(1, min(3, int(row[1].strip())))
                except ValueError:
                    errors.append(f"row {idx}: bad severity {row[1]!r}")
                    continue
            if not word_raw:
                continue
            # Пропускаем заголовок типа "word,severity"
            if idx == 1 and word_raw.lower() in {"word", "слово", "запись"}:
                continue
            w = normalize_text(word_raw)
            if len(w) < 3:
                errors.append(f"row {idx}: too short {word_raw!r}")
                continue
            normalized[w] = severity
    except csv.Error as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Не удалось распарсить CSV: {exc}",
        )

    if not normalized:
        return ImportReport(imported=0, skipped=0, errors=errors)
    values = [
        {"tenant_id": tenant.id, "word": w, "severity": s}
        for w, s in normalized.items()
    ]
    stmt = (
        pg_insert(ProfanityDict)
        .values(values)
        .on_conflict_do_nothing(constraint="uq_profanity_tenant_word")
    )
    result = await session.execute(stmt)
    imported = result.rowcount or 0
    skipped = len(values) - imported
    if imported:
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="dictionary.import", target_type="profanity_dict",
            payload={
                "imported": imported, "skipped": skipped, "filename": file.filename,
                "size_bytes": len(raw_bytes), "error_rows": len(errors),
            },
        )
    await session.commit()
    return ImportReport(imported=imported, skipped=skipped, errors=errors)


@router.get("/dictionary/export")
async def export_dictionary_csv(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    rows = (await session.execute(
        select(ProfanityDict.word, ProfanityDict.severity).where(
            ProfanityDict.tenant_id == tenant.id
        ).order_by(ProfanityDict.word.asc())
    )).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["word", "severity"])
    for w, s in rows:
        writer.writerow([w, s])
    today = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    filename = f"profanity_{tenant.slug}_{today}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ─── Violations ───────────────────────────────────────────────────────────


class ViolationOut(BaseModel):
    id: uuid.UUID
    chat_id: uuid.UUID
    external_user_id: int
    external_message_id: str
    matched: list
    kind: ViolationKind
    level: int | None
    action_taken: str | None
    whitelisted: bool
    message_text: str | None = None
    author_name: str | None = None
    author_username: str | None = None
    ts: datetime
    model_config = {"from_attributes": True}


class ViolationListResponse(BaseModel):
    items: list[ViolationOut]
    total: int
    limit: int
    offset: int


@router.get("/violations", response_model=ViolationListResponse)
async def list_violations(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    chat_id: uuid.UUID | None = None,
    user_id: int | None = None,
    kind: ViolationKind | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    base = select(Violation).where(Violation.tenant_id == tenant.id)
    if chat_id is not None:
        base = base.where(Violation.chat_id == chat_id)
    if user_id is not None:
        base = base.where(Violation.external_user_id == user_id)
    if kind is not None:
        base = base.where(Violation.kind == kind)
    if since is not None:
        base = base.where(Violation.ts >= since)
    if until is not None:
        base = base.where(Violation.ts <= until)
    total = (await session.execute(
        select(func.count()).select_from(base.subquery())
    )).scalar_one()
    rows = (await session.execute(
        base.order_by(Violation.ts.desc()).limit(limit).offset(offset)
    )).scalars().all()
    return ViolationListResponse(items=rows, total=total, limit=limit, offset=offset)


# ─── Mutes ────────────────────────────────────────────────────────────────


class MuteOut(BaseModel):
    id: uuid.UUID
    chat_id: uuid.UUID
    external_user_id: int
    level: int
    mute_until: datetime | None
    lifetime_count: int
    month_count: int
    last_violation_at: datetime | None
    model_config = {"from_attributes": True}


class MuteApply(BaseModel):
    chat_id: uuid.UUID
    external_user_id: int
    duration_minutes: int | None = None  # None = бессрочный
    reason: str | None = None


class MuteRelease(BaseModel):
    chat_id: uuid.UUID
    external_user_id: int
    reason: str | None = None


class KickRequest(BaseModel):
    chat_id: uuid.UUID
    external_user_id: int
    reason: str | None = None


async def _get_tenant_chat(session, tenant_id: uuid.UUID, chat_id: uuid.UUID) -> Chat:
    chat = (await session.execute(
        select(Chat).where(Chat.id == chat_id, Chat.tenant_id == tenant_id)
    )).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found in tenant")
    return chat


async def _mirror_mute_redis(
    *, external_chat_id: int, external_user_id: int, mute_until: datetime | None
) -> None:
    """Best-effort зеркало mute в Redis — pre-check адаптера читает именно его."""
    try:
        r = Redis.from_url(settings.redis_url, decode_responses=True)
        try:
            await apply_redis_mute(
                r,
                external_chat_id=external_chat_id,
                external_user_id=external_user_id,
                mute_until=mute_until,
                now_ts=datetime.now(tz=timezone.utc),
            )
        finally:
            await r.aclose()
    except Exception:
        pass


@router.get("/mutes", response_model=list[MuteOut])
async def list_mutes(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    active_only: bool = True,
):
    base = select(MuteState).where(MuteState.tenant_id == tenant.id)
    if active_only:
        base = base.where(active_mute_clause(datetime.now(tz=timezone.utc)))
    rows = (await session.execute(
        base.order_by(MuteState.updated_at.desc())
    )).scalars().all()
    return rows


@router.post("/mutes/release", status_code=status.HTTP_204_NO_CONTENT)
async def release_mute(
    payload: MuteRelease,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Снятие мута: тот же путь, что и approve unblock-заявки
    (`release_mute_core` — сброс mute_until и level), плюс удаление Redis-ключа.

    Redis-ключ удаляется через `external_chat_id`, который читаем из chats.
    """
    chat = (await session.execute(
        select(Chat).where(Chat.id == payload.chat_id, Chat.tenant_id == tenant.id)
    )).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found in tenant")
    mute = (await session.execute(
        select(MuteState).where(
            MuteState.tenant_id == tenant.id,
            MuteState.chat_id == payload.chat_id,
            MuteState.external_user_id == payload.external_user_id,
        )
    )).scalar_one_or_none()
    if mute is None:
        raise HTTPException(status_code=404, detail="MuteState not found")
    await release_mute_core(
        session,
        mute=mute,
        actor_user_id=actor.user_id,
        reason=payload.reason,
        action_label="mute.release",
        audit_payload_extra={"external_chat_id": chat.external_chat_id, "via": "ui"},
    )
    await session.commit()

    # Redis-ключ — best-effort
    try:
        r = Redis.from_url(settings.redis_url, decode_responses=True)
        await r.delete(f"mute:{chat.external_chat_id}:{payload.external_user_id}")
        await r.aclose()
    except Exception:
        pass


@router.post("/mutes/apply", response_model=MuteOut, status_code=status.HTTP_201_CREATED)
async def apply_mute(
    payload: MuteApply,
    actor: OperatorDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Ручная блокировка участника (спам/реклама — без нарушения по словарю).

    Сообщения пользователя начинают автоматически удаляться ботом
    (soft-mute pre-check адаптера по Redis-ключу). duration_minutes=None —
    бессрочно до ручного снятия через /mutes/release.
    """
    chat = await _get_tenant_chat(session, tenant.id, payload.chat_id)
    mute = await apply_manual_mute(
        session,
        tenant_id=tenant.id,
        chat_id=chat.id,
        external_user_id=payload.external_user_id,
        duration_minutes=payload.duration_minutes,
        reason=payload.reason,
        actor_user_id=actor.user_id,
        audit_payload_extra={"external_chat_id": chat.external_chat_id},
    )
    await session.commit()
    await _mirror_mute_redis(
        external_chat_id=chat.external_chat_id,
        external_user_id=payload.external_user_id,
        mute_until=mute.mute_until,
    )
    return mute


@router.post("/mutes/kick", response_model=MuteOut, status_code=status.HTTP_201_CREATED)
async def kick_member(
    payload: KickRequest,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Исключить участника из чата через MAX API (block=True — вход запрещён).

    ВАЖНО: снять ban через Bot API нельзя — только вручную в клиенте MAX
    администратором чата. Поэтому операция только для tenant_admin.
    Дополнительно ставим бессрочный soft-mute: если ban снимут в клиенте,
    сообщения пользователя всё равно будут удаляться до снятия блокировки в UI.
    """
    chat = await _get_tenant_chat(session, tenant.id, payload.chat_id)
    if chat.chat_type != "chat":
        raise HTTPException(status_code=400, detail="Исключить можно только из группового чата")
    bot_row = (await session.execute(
        select(Bot).where(Bot.id == chat.bot_id)
    )).scalar_one_or_none()
    if bot_row is None or not bot_row.token_encrypted:
        raise HTTPException(status_code=409, detail="У чата нет бота с токеном — kick невозможен")

    from app.services.max_factory import make_max_bot
    mb = make_max_bot(decrypt(bot_row.token_encrypted))
    try:
        await mb.kick_chat_member(
            chat_id=chat.external_chat_id, user_id=payload.external_user_id, block=True
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                "MAX API не смог исключить участника "
                f"(проверьте права бота «Управление участниками»): {exc}"
            ),
        )
    finally:
        try:
            await mb.close_session()
        except Exception:
            pass

    mute = await apply_manual_mute(
        session,
        tenant_id=tenant.id,
        chat_id=chat.id,
        external_user_id=payload.external_user_id,
        duration_minutes=None,
        reason=payload.reason,
        actor_user_id=actor.user_id,
        audit_action="member.kick",
        audit_payload_extra={"external_chat_id": chat.external_chat_id, "kick_block": True},
    )
    await session.commit()
    await _mirror_mute_redis(
        external_chat_id=chat.external_chat_id,
        external_user_id=payload.external_user_id,
        mute_until=mute.mute_until,
    )
    return mute


# ─── Chat members (подборщик участника для ручной блокировки) ─────────────


class ChatMemberOut(BaseModel):
    user_id: int
    name: str | None
    username: str | None
    is_admin: bool
    is_bot: bool


class ChatMembersResponse(BaseModel):
    items: list[ChatMemberOut]
    total: int


def _member_out(member) -> ChatMemberOut:
    first = (getattr(member, "first_name", None) or "").strip()
    last = (getattr(member, "last_name", None) or "").strip()
    full = " ".join(p for p in (first, last) if p)
    username = getattr(member, "username", None)
    return ChatMemberOut(
        user_id=int(member.user_id),
        name=full or None,
        username=username.strip() if isinstance(username, str) and username.strip() else None,
        is_admin=bool(getattr(member, "is_admin", False) or getattr(member, "is_owner", False)),
        is_bot=bool(getattr(member, "is_bot", False)),
    )


def _member_matches_q(m: ChatMemberOut, q: str) -> bool:
    q = q.strip().lower()
    if not q:
        return True
    hay = " ".join(
        filter(None, [m.name, f"@{m.username}" if m.username else None, str(m.user_id)])
    ).lower()
    return q in hay


@router.get("/chats/{chat_id}/members", response_model=ChatMembersResponse)
async def list_chat_members(
    chat_id: uuid.UUID,
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    q: str | None = None,
):
    """Состав группового чата из MAX — для интерактивного подбора участника
    в форме ручной блокировки (оператор не должен вводить user_id вслепую).

    Выкачиваем постранично (count=100, предохранитель 10 страниц = 1000).
    Фильтр `q` — подстрока по имени/@username/user_id.
    """
    chat = await _get_tenant_chat(session, tenant.id, chat_id)
    if chat.chat_type != "chat":
        raise HTTPException(status_code=400, detail="Состав доступен только для групповых чатов")
    bot_row = (await session.execute(
        select(Bot).where(Bot.id == chat.bot_id)
    )).scalar_one_or_none()
    if bot_row is None or not bot_row.token_encrypted:
        raise HTTPException(status_code=409, detail="У чата нет бота с токеном")

    from app.services.max_factory import make_max_bot
    mb = make_max_bot(decrypt(bot_row.token_encrypted))
    members: list = []
    try:
        marker = None
        for _ in range(10):  # предохранитель: максимум 1000 участников
            res = await mb.get_chat_members(
                chat_id=chat.external_chat_id, count=100, marker=marker
            )
            members.extend(getattr(res, "members", None) or [])
            marker = getattr(res, "marker", None)
            if marker is None:
                break
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"MAX API не отдал состав чата (проверьте права бота): {exc}",
        )
    finally:
        try:
            await mb.close_session()
        except Exception:
            pass

    items = [_member_out(m) for m in members]
    if q:
        items = [m for m in items if _member_matches_q(m, q)]
    items.sort(key=lambda m: (m.name or "").lower())
    return ChatMembersResponse(items=items, total=len(items))


# ─── Phishing ─────────────────────────────────────────────────────────────


class PhishingOut(BaseModel):
    id: uuid.UUID
    pattern: str
    kind: PhishingKind
    note: str | None
    active: bool
    created_at: datetime
    model_config = {"from_attributes": True}


class PhishingCreate(BaseModel):
    pattern: str = Field(min_length=2, max_length=512)
    kind: PhishingKind
    note: str | None = None
    active: bool = True


class PhishingUpdate(BaseModel):
    pattern: str | None = None
    kind: PhishingKind | None = None
    note: str | None = None
    active: bool | None = None


class PhishingTestRequest(BaseModel):
    url: str = Field(min_length=1)


class PhishingTestResponse(BaseModel):
    matched: bool
    pattern_id: uuid.UUID | None = None
    pattern: str | None = None
    kind: PhishingKind | None = None


@router.get("/phishing", response_model=list[PhishingOut])
async def list_phishing(_: AdminDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(
        select(PhishingPattern).where(PhishingPattern.tenant_id == tenant.id)
        .order_by(PhishingPattern.created_at.desc())
    )).scalars().all()
    return rows


@router.post("/phishing", response_model=PhishingOut, status_code=status.HTTP_201_CREATED)
async def create_phishing(
    payload: PhishingCreate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    try:
        validate_phishing_pattern(payload.kind, payload.pattern)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    row = PhishingPattern(
        tenant_id=tenant.id,
        pattern=payload.pattern.strip(),
        kind=payload.kind,
        note=payload.note,
        active=payload.active,
    )
    session.add(row)
    try:
        await session.flush()
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="phishing.create", target_type="phishing_pattern", target_id=str(row.id),
            payload={"kind": row.kind.value, "pattern": row.pattern, "active": row.active},
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=f"Не удалось создать: {exc}")
    invalidate_phishing(tenant.id)
    await session.refresh(row)
    return row


@router.put("/phishing/{pattern_id}", response_model=PhishingOut)
async def update_phishing(
    pattern_id: uuid.UUID,
    payload: PhishingUpdate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    row = (await session.execute(
        select(PhishingPattern).where(
            PhishingPattern.id == pattern_id, PhishingPattern.tenant_id == tenant.id
        )
    )).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Pattern not found")
    if payload.pattern is not None or payload.kind is not None:
        try:
            validate_phishing_pattern(
                payload.kind or row.kind,
                payload.pattern.strip() if payload.pattern is not None else row.pattern,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    diff: dict = {}
    if payload.pattern is not None and payload.pattern.strip() != row.pattern:
        diff["pattern"] = {"old": row.pattern, "new": payload.pattern.strip()}
        row.pattern = payload.pattern.strip()
    if payload.kind is not None and payload.kind != row.kind:
        diff["kind"] = {"old": row.kind.value, "new": payload.kind.value}
        row.kind = payload.kind
    if payload.note is not None and payload.note != row.note:
        diff["note"] = {"old": row.note, "new": payload.note}
        row.note = payload.note
    if payload.active is not None and payload.active != row.active:
        diff["active"] = {"old": row.active, "new": payload.active}
        row.active = payload.active
    if diff:
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="phishing.update", target_type="phishing_pattern", target_id=str(row.id),
            payload={"changes": diff},
        )
    await session.commit()
    invalidate_phishing(tenant.id)
    await session.refresh(row)
    return row


@router.delete("/phishing/{pattern_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_phishing(
    pattern_id: uuid.UUID,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    target = (await session.execute(
        select(PhishingPattern).where(
            PhishingPattern.id == pattern_id, PhishingPattern.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="Pattern not found")
    await session.execute(
        delete(PhishingPattern).where(
            PhishingPattern.id == pattern_id, PhishingPattern.tenant_id == tenant.id,
        )
    )
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="phishing.delete", target_type="phishing_pattern", target_id=str(pattern_id),
        payload={"pattern": target.pattern, "kind": target.kind.value},
    )
    await session.commit()
    invalidate_phishing(tenant.id)


@router.post("/phishing/test", response_model=PhishingTestResponse)
async def test_phishing(
    payload: PhishingTestRequest,
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Прогоняет URL через все активные патерны тенанта и возвращает первое совпадение."""
    import re as _re
    url = payload.url.strip()
    if not url:
        return PhishingTestResponse(matched=False)
    rows = (await session.execute(
        select(PhishingPattern).where(
            PhishingPattern.tenant_id == tenant.id,
            PhishingPattern.active.is_(True),
        )
    )).scalars().all()

    # Очень упрощённый домен extractor
    def _extract_domain(u: str) -> str:
        s = u.lower()
        s = _re.sub(r"^https?://", "", s)
        s = s.split("/", 1)[0]
        s = s.split("?", 1)[0]
        s = s.split(":", 1)[0]
        return s

    domain = _extract_domain(url)
    for p in rows:
        if p.kind == PhishingKind.exact and url == p.pattern:
            return PhishingTestResponse(matched=True, pattern_id=p.id, pattern=p.pattern, kind=p.kind)
        if p.kind == PhishingKind.domain:
            target = p.pattern.lower()
            if domain == target or domain.endswith("." + target):
                return PhishingTestResponse(matched=True, pattern_id=p.id, pattern=p.pattern, kind=p.kind)
        if p.kind == PhishingKind.regex:
            if not regex_is_safe(p.pattern):
                continue
            try:
                if _re.search(p.pattern, url[:2048]):
                    return PhishingTestResponse(matched=True, pattern_id=p.id, pattern=p.pattern, kind=p.kind)
            except _re.error:
                continue
    return PhishingTestResponse(matched=False)


# ─── Whitelist ────────────────────────────────────────────────────────────


class WhitelistOut(BaseModel):
    id: uuid.UUID
    scope: WhitelistScope
    chat_id: uuid.UUID | None
    external_user_id: int
    note: str | None
    created_at: datetime
    model_config = {"from_attributes": True}


class WhitelistCreate(BaseModel):
    external_user_id: int
    scope: WhitelistScope = WhitelistScope.tenant
    chat_id: uuid.UUID | None = None
    note: str | None = None


@router.get("/whitelist", response_model=list[WhitelistOut])
async def list_whitelist(_: AdminDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(
        select(Whitelist).where(Whitelist.tenant_id == tenant.id)
        .order_by(Whitelist.created_at.desc())
    )).scalars().all()
    return rows


@router.post("/whitelist", response_model=WhitelistOut, status_code=status.HTTP_201_CREATED)
async def create_whitelist(
    payload: WhitelistCreate,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    if payload.scope == WhitelistScope.chat and not payload.chat_id:
        raise HTTPException(status_code=400, detail="chat_id обязателен для scope=chat")
    row = Whitelist(
        tenant_id=tenant.id,
        scope=payload.scope,
        chat_id=payload.chat_id if payload.scope == WhitelistScope.chat else None,
        external_user_id=payload.external_user_id,
        note=payload.note,
    )
    session.add(row)
    try:
        await session.flush()
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="whitelist.create", target_type="whitelist", target_id=str(row.id),
            payload={
                "external_user_id": row.external_user_id,
                "scope": row.scope.value,
                "chat_id": str(row.chat_id) if row.chat_id else None,
                "note": row.note,
            },
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=f"Не удалось создать (вероятно, дубликат): {exc}")
    await session.refresh(row)
    return row


@router.delete("/whitelist/{wl_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_whitelist(
    wl_id: uuid.UUID,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    target = (await session.execute(
        select(Whitelist).where(
            Whitelist.id == wl_id, Whitelist.tenant_id == tenant.id,
        )
    )).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=404, detail="Whitelist entry not found")
    await session.execute(
        delete(Whitelist).where(
            Whitelist.id == wl_id, Whitelist.tenant_id == tenant.id,
        )
    )
    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="whitelist.delete", target_type="whitelist", target_id=str(wl_id),
        payload={
            "external_user_id": target.external_user_id,
            "scope": target.scope.value,
        },
    )
    await session.commit()
