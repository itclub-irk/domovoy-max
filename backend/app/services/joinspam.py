"""Антискам-детектор массовых добавлений (трек «Служба ЖКХ ИО»).

По событию `user_added`: считаем в Redis окно «субъект задействован в N чатах
за T минут». Два субъекта детекции используют `user_id` и `inviter_id`:
- добавляемый пользователь (классика «один и тот же человек во много чатов»);
- приглашающий (`inviter_id`) — скамер массово добавляет жертв/ботов,
  счётчик идёт по пригласившему, инцидент с subject_kind='inviter'.
Вступление по invite-link (inviter_id=None) трекается по пользователю.

Пороги — `tenants.settings`:
- `joinspam_chats_threshold` (дефолт 5) — сколько чатов за окно считать аномалией;
- `joinspam_window_minutes` (дефолт 10) — ширина окна;
- `joinspam_auto_kick` (дефолт False) — авто-удаление из чата по blacklist
  (дефолтное действие — только алерт, решение принимает оператор).

Исключения:
- субъект в `RegionalWhitelist` — детектор молчит (законные массовые
  добавления, например председатель совета дома или сотрудник УК);
- субъект в `JoinBlacklist` — не инцидент, а audit `joinspam.blacklist_join`
  (+ опциональный авто-kick).

Инцидент дедуплицируется: не создаём второй open-инцидент на того же
субъекта того же вида — вместо этого обновляем снимок чатов. Гонку двух
одновременных событий (разные поллеры) ловит частичный уникальный индекс
`uq_joinspam_open_subject` в БД: проигравший INSERT получает IntegrityError
и обновляет инцидент победителя.

Списки whitelist/blacklist кэшируются в Redis на тенант (TTL 60с, ключи
`joinspam:wl:{tenant}` / `joinspam:bl:{tenant}`, значение — JSON-список id).
При CRUD списков кэш сбрасывается; при промахе читаем БД и прогреваем.
Redis недоступен → списки читаем из БД напрямую, окно детектора молчит,
и пишется error-событие `user_added.joinspam_failed` со счётчиком — потеря
событий не остаётся молчаливой.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import Counter

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models.core import Chat, Tenant
from app.db.models.region import JoinBlacklist, JoinSpamIncident, RegionalWhitelist
from app.db.session import AsyncSessionLocal
from app.services.audit_service import write_audit

log = structlog.get_logger()

DEFAULT_CHATS_THRESHOLD = 5
DEFAULT_WINDOW_MINUTES = 10

# TTL кэша списков whitelist/blacklist (секунды).
TRUST_LIST_TTL_SECONDS = 60

# Счётчик событий, для которых окно детектора не посчитано (Redis недоступен).
# Включается в лог-событие user_added.joinspam_failed, чтобы потеря была
# видна без внешнего метрик-стека.
_window_failures: Counter[str] = Counter()


def get_joinspam_settings(settings: dict | None) -> tuple[int, int, bool]:
    """Пороги детектора из `tenants.settings` с безопасными дефолтами."""
    s = settings or {}
    try:
        threshold = int(s.get("joinspam_chats_threshold", DEFAULT_CHATS_THRESHOLD))
        window = int(s.get("joinspam_window_minutes", DEFAULT_WINDOW_MINUTES))
    except (TypeError, ValueError):
        threshold, window = DEFAULT_CHATS_THRESHOLD, DEFAULT_WINDOW_MINUTES
    auto_kick = bool(s.get("joinspam_auto_kick", False))
    return max(1, threshold), max(1, window), auto_kick


# ─── Кэш списков whitelist / blacklist ───────────────────────────────────


def trust_cache_key(kind: str, tenant_id: uuid.UUID) -> str:
    """Ключ кэша списка: kind — "wl" (whitelist) или "bl" (blacklist)."""
    return f"joinspam:{kind}:{tenant_id}"


async def invalidate_trust_cache(
    redis: Redis | None, tenant_id: uuid.UUID, *kinds: str
) -> None:
    """Сбросить кэш whitelist/blacklist тенанта после CRUD списка.

    kinds — "wl" и/или "bl"; без аргументов сбрасываются оба. Redis — best
    effort: недоступность не должна ломать изменение списка (кэш доживёт TTL).
    """
    if redis is None:
        return
    for kind in kinds or ("wl", "bl"):
        try:
            await redis.delete(trust_cache_key(kind, tenant_id))
        except Exception as exc:
            log.warning("joinspam.cache_invalidate_failed",
                        tenant_id=str(tenant_id), cache=kind, error=str(exc))


async def _cached_ids(redis: Redis | None, tenant_id: uuid.UUID, kind: str) -> set[int] | None:
    """Множество external_user_id из кэша; None — кэша нет или Redis недоступен."""
    if redis is None:
        return None
    key = trust_cache_key(kind, tenant_id)
    try:
        raw = await redis.get(key)
    except Exception as exc:
        log.warning("joinspam.cache_read_failed",
                    tenant_id=str(tenant_id), cache=kind, error=str(exc))
        return None
    if raw is None:
        return None
    try:
        return {int(x) for x in json.loads(raw)}
    except (TypeError, ValueError):
        log.warning("joinspam.cache_corrupted", tenant_id=str(tenant_id), cache=kind)
        return None


async def _warm_cache(
    redis: Redis | None, tenant_id: uuid.UUID, kind: str, ids: set[int]
) -> None:
    if redis is None:
        return
    try:
        await redis.set(
            trust_cache_key(kind, tenant_id),
            json.dumps(sorted(ids)),
            ex=TRUST_LIST_TTL_SECONDS,
        )
    except Exception as exc:
        log.warning("joinspam.cache_write_failed",
                    tenant_id=str(tenant_id), cache=kind, error=str(exc))


async def _load_trust_lists(
    redis: Redis | None, tenant_id: uuid.UUID
) -> tuple[set[int], set[int]]:
    """Множества id whitelist и blacklist тенанта (кэш → БД → прогрев).

    Один запрос к БД на оба списка вместо двух запросов на каждое событие:
    при попадании в кэш БД не трогаем вовсе.
    """
    wl = await _cached_ids(redis, tenant_id, "wl")
    bl = await _cached_ids(redis, tenant_id, "bl")
    if wl is not None and bl is not None:
        return wl, bl

    wl_loaded = bl_loaded = False
    async with AsyncSessionLocal() as s:
        if wl is None:
            rows = (await s.execute(select(RegionalWhitelist.external_user_id).where(
                RegionalWhitelist.tenant_id == tenant_id,
            ))).scalars().all()
            wl = {int(x) for x in rows}
            wl_loaded = True
        if bl is None:
            rows = (await s.execute(select(JoinBlacklist.external_user_id).where(
                JoinBlacklist.tenant_id == tenant_id,
            ))).scalars().all()
            bl = {int(x) for x in rows}
            bl_loaded = True
    if wl_loaded:
        await _warm_cache(redis, tenant_id, "wl", wl)
    if bl_loaded:
        await _warm_cache(redis, tenant_id, "bl", bl)
    return wl, bl


async def load_whitelist_ids(redis: Redis | None, tenant_id: uuid.UUID) -> set[int]:
    """Whitelist тенанта через общий кэш списков (кэш → БД → прогрев).

    Публичная обёртка над `_load_trust_lists` для потребителей вне joinspam
    (освобождение от модерации): инвалидация кэша — общая, `joinspam:wl`.
    """
    wl, _ = await _load_trust_lists(redis, tenant_id)
    return wl


def _record_window_failure(tenant_id: uuid.UUID) -> int:
    """Учесть событие, для которого окно детектора не посчитано."""
    key = str(tenant_id)
    _window_failures[key] += 1
    return _window_failures[key]


async def _bump_failure_metric(redis: Redis | None, tenant_id: uuid.UUID) -> None:
    """Best-effort метрика в Redis: Redis «жив», но операция окна упала."""
    if redis is None:
        return
    try:
        await redis.incr(f"joinspam:failures:{tenant_id}")
    except Exception:
        pass


async def _resolve_member_name(
    max_bot, external_chat_id: int, user_id: int
) -> str | None:
    """Best-effort имя участника через MAX API (нужно для inviter-инцидентов:
    событие user_added несёт имя только добавляемого, не приглашающего)."""
    if max_bot is None:
        return None
    try:
        member = await max_bot.get_chat_member(
            chat_id=external_chat_id, user_id=user_id
        )
    except Exception as exc:
        log.warning("joinspam.member_name_failed",
                    chat_id=external_chat_id, subject_id=user_id, error=str(exc))
        return None
    if member is None:
        return None
    first = (getattr(member, "first_name", None) or "").strip()
    last = (getattr(member, "last_name", None) or "").strip()
    full = " ".join(p for p in (first, last) if p)
    if full:
        return full
    username = getattr(member, "username", None)
    if isinstance(username, str) and username.strip():
        return username.strip()
    return None


async def handle_user_added(
    redis: Redis | None,
    *,
    tenant_id: uuid.UUID,
    tenant_settings: dict | None,
    external_chat_id: int,
    chat_title: str | None,
    user_id: int,
    user_name: str | None,
    inviter_id: int | None = None,
    max_bot=None,
) -> dict:
    """Обработать событие user_added. Возвращает сводку для логов/тестов.

    Детекция учитывает добавляемого пользователя и пригласившего (`inviter_id`):
    - добавляемый пользователь (классика «один и тот же человек во много
      чатов за окно») — возвращается как основной outcome;
    - приглашающий (`inviter_id`), если есть и не совпадает с пользователем —
      скамер массово добавляет жертв/ботов; outcome складывается в ключ
      `inviter` возвращаемого dict.
    Вступление по invite-link (inviter_id=None) трекается только по
    пользователю.

    `max_bot` — клиент maxapi (нужен только для авто-kick по blacklist).
    Ошибки не пробрасываем наружу — событие уже обработано адаптером.
    """
    threshold, window_minutes, auto_kick = get_joinspam_settings(tenant_settings)

    out = await _track_subject(
        redis,
        tenant_id=tenant_id,
        threshold=threshold,
        window_minutes=window_minutes,
        auto_kick=auto_kick,
        external_chat_id=external_chat_id,
        chat_title=chat_title,
        subject_id=user_id,
        subject_name=user_name,
        kind="added_user",
        inviter_id=inviter_id,
        max_bot=max_bot,
    )

    if inviter_id is not None and inviter_id != user_id:
        out["inviter"] = await _track_subject(
            redis,
            tenant_id=tenant_id,
            threshold=threshold,
            window_minutes=window_minutes,
            auto_kick=auto_kick,
            external_chat_id=external_chat_id,
            chat_title=chat_title,
            subject_id=inviter_id,
            subject_name=None,
            kind="inviter",
            inviter_id=None,
            max_bot=max_bot,
        )
    return out


async def _track_subject(
    redis: Redis | None,
    *,
    tenant_id: uuid.UUID,
    threshold: int,
    window_minutes: int,
    auto_kick: bool,
    external_chat_id: int,
    chat_title: str | None,
    subject_id: int,
    subject_name: str | None,
    kind: str,
    inviter_id: int | None,
    max_bot=None,
) -> dict:
    """Окно детектора по одному субъекту (added_user|inviter).

    Whitelist → молчим; blacklist → audit (+ опциональный авто-kick);
    иначе Redis-окно «субъект задействован в N чатах за T минут» → инцидент.
    """
    base = {"kind": kind, "subject_id": subject_id}

    # Списки тенанта: Redis-кэш (TTL 60с) → БД + прогрев. Redis недоступен —
    # читаем БД напрямую: whitelist/blacklist работают и без Redis.
    wl_ids, bl_ids = await _load_trust_lists(redis, tenant_id)
    if subject_id in wl_ids:
        return {"outcome": "whitelisted", **base}

    if subject_id in bl_ids:
        kicked = False
        if auto_kick and max_bot is not None:
            try:
                await max_bot.kick_chat_member(external_chat_id, subject_id, block=False)
                kicked = True
            except Exception as exc:
                log.warning("joinspam.auto_kick_failed",
                            chat_id=external_chat_id, subject_id=subject_id,
                            kind=kind, error=str(exc))
        async with AsyncSessionLocal() as s:
            await write_audit(
                s, tenant_id=tenant_id, actor_user_id=None,
                action="joinspam.blacklist_join", target_type="external_user",
                target_id=str(subject_id),
                payload={
                    "external_chat_id": external_chat_id,
                    "chat_title": chat_title,
                    "user_name": subject_name,
                    "auto_kicked": kicked,
                    "subject_kind": kind,
                },
            )
            await s.commit()
        return {"outcome": "blacklisted", "auto_kicked": kicked, **base}

    # Окно в Redis: sorted set «время добавления → чат». Без Redis детектор
    # молчит — это лучше, чем падать, но потеря события логируется явно.
    if redis is None:
        failures = _record_window_failure(tenant_id)
        log.error("user_added.joinspam_failed", tenant_id=str(tenant_id),
                  subject_id=subject_id, kind=kind, reason="redis_unavailable",
                  failure_count=failures)
        return {"outcome": "skipped_no_redis", **base}

    key = f"joinspam:{tenant_id}:{kind}:{subject_id}"
    now_ms = int(time.time() * 1000)
    cutoff = now_ms - window_minutes * 60 * 1000
    try:
        await redis.zadd(key, {str(external_chat_id): now_ms})
        await redis.zremrangebyscore(key, 0, cutoff)
        await redis.expire(key, window_minutes * 60)
        chats_in_window = await redis.zcard(key)
        chat_snapshot = None
        if chats_in_window >= threshold:
            chat_snapshot = sorted((await redis.zrange(key, 0, -1)), key=lambda c: int(c))
    except Exception as exc:
        # Redis отвалился на лету: списки уже проверены, окно — увы, нет.
        # Событие не теряем молча: error-лог со счётчиком + метрика, если жива.
        failures = _record_window_failure(tenant_id)
        log.error("user_added.joinspam_failed", tenant_id=str(tenant_id),
                  subject_id=subject_id, kind=kind, reason="redis_error",
                  failure_count=failures, error=str(exc))
        await _bump_failure_metric(redis, tenant_id)
        return {"outcome": "skipped_redis_error", **base}

    if chat_snapshot is None:
        return {"outcome": "below_threshold", "count": chats_in_window, **base}

    # Имя субъекта в событии user_added есть только у добавляемого; у
    # приглашающего его нет — подтягиваем из MAX (best-effort, только когда
    # инцидент действительно складывается, а не на каждое добавление).
    if subject_name is None:
        subject_name = await _resolve_member_name(max_bot, external_chat_id, subject_id)

    snapshot = [
        {"external_chat_id": int(c), "title": chat_title if int(c) == external_chat_id else None}
        for c in chat_snapshot
    ]

    async with AsyncSessionLocal() as s:
        open_incident = (await s.execute(select(JoinSpamIncident).where(
            JoinSpamIncident.tenant_id == tenant_id,
            JoinSpamIncident.external_user_id == subject_id,
            JoinSpamIncident.subject_kind == kind,
            JoinSpamIncident.status == "open",
        ))).scalar_one_or_none()
        if open_incident is not None:
            _refresh_incident(open_incident, snapshot, window_minutes)
            if open_incident.user_name is None and subject_name:
                open_incident.user_name = subject_name
            await s.commit()
            return {"outcome": "incident_updated", "incident_id": str(open_incident.id), **base}

        incident = JoinSpamIncident(
            tenant_id=tenant_id,
            external_user_id=subject_id,
            user_name=subject_name,
            subject_kind=kind,
            inviter_id=inviter_id,
            chat_ids=snapshot,
            chats_count=len(snapshot),
            window_minutes=window_minutes,
        )
        s.add(incident)
        await write_audit(
            s, tenant_id=tenant_id, actor_user_id=None,
            action="joinspam.incident_create", target_type="external_user",
            target_id=str(subject_id),
            payload={
                "chats_count": len(snapshot),
                "window_minutes": window_minutes,
                "threshold": threshold,
                "user_name": subject_name,
                "subject_kind": kind,
                "inviter_id": inviter_id,
                "chat_ids": [c["external_chat_id"] for c in snapshot],
            },
        )
        try:
            await s.commit()
        except IntegrityError:
            # Гонка поллеров: параллельное событие уже создало open-инцидент,
            # уникальный частичный индекс не пустил второй. Откатываем ветку
            # и обновляем инцидент победителя (семантика дедупа).
            await s.rollback()
            open_incident = (await s.execute(select(JoinSpamIncident).where(
                JoinSpamIncident.tenant_id == tenant_id,
                JoinSpamIncident.external_user_id == subject_id,
                JoinSpamIncident.subject_kind == kind,
                JoinSpamIncident.status == "open",
            ))).scalar_one_or_none()
            if open_incident is None:
                raise
            _refresh_incident(open_incident, snapshot, window_minutes)
            if open_incident.user_name is None and subject_name:
                open_incident.user_name = subject_name
            await s.commit()
            log.info("joinspam.incident_race_resolved", tenant_id=str(tenant_id),
                     subject_id=subject_id, kind=kind,
                     incident_id=str(open_incident.id))
            return {"outcome": "incident_updated", "incident_id": str(open_incident.id), **base}
        log.info("joinspam.incident_created", tenant_id=str(tenant_id),
                 subject_id=subject_id, kind=kind, chats_count=len(snapshot))
        return {"outcome": "incident_created", "incident_id": str(incident.id), **base}


def _refresh_incident(
    incident: JoinSpamIncident, snapshot: list[dict], window_minutes: int
) -> None:
    """Обновить снимок окна у существующего open-инцидента."""
    incident.chat_ids = snapshot
    incident.chats_count = len(snapshot)
    incident.window_minutes = window_minutes


async def get_tenant_joinspam_settings(session, tenant_id: uuid.UUID) -> dict:
    """Прочитать `tenants.settings` (для адаптера, где нет TenantDep)."""
    tenant = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    return (tenant.settings or {}) if tenant is not None else {}


async def resolve_incident(
    *,
    incident_id: uuid.UUID,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    action: str,
    note: str | None = None,
    redis: Redis | None = None,
) -> JoinSpamIncident | None:
    """Закрыть инцидент: kicked | blacklisted | dismissed.

    При `blacklisted` дополнительно создаёт запись в JoinBlacklist и сбрасывает
    кэш blacklist тенанта (если передан Redis-клиент).
    Возвращает обновлённый инцидент или None, если не найден/чужой.
    """
    from datetime import datetime, timezone

    async with AsyncSessionLocal() as s:
        incident = (await s.execute(select(JoinSpamIncident).where(
            JoinSpamIncident.id == incident_id,
            JoinSpamIncident.tenant_id == tenant_id,
        ))).scalar_one_or_none()
        if incident is None:
            return None
        if incident.status != "open":
            return incident

        incident.status = "dismissed" if action == "dismissed" else "resolved"
        incident.action_taken = action
        incident.resolved_by_user_id = actor_user_id
        incident.resolved_at = datetime.now(tz=timezone.utc)

        if action == "blacklisted":
            exists = (await s.execute(select(JoinBlacklist).where(
                JoinBlacklist.tenant_id == tenant_id,
                JoinBlacklist.external_user_id == incident.external_user_id,
            ))).scalar_one_or_none()
            if exists is None:
                s.add(JoinBlacklist(
                    tenant_id=tenant_id,
                    external_user_id=incident.external_user_id,
                    user_name=incident.user_name,
                    reason=note or f"Скам: добавлен в {incident.chats_count} чатов за {incident.window_minutes} мин",
                    added_by=actor_user_id,
                ))

        await write_audit(
            s, tenant_id=tenant_id, actor_user_id=actor_user_id,
            action=f"joinspam.incident_{action}", target_type="join_spam_incident",
            target_id=str(incident.id),
            payload={
                "external_user_id": incident.external_user_id,
                "chats_count": incident.chats_count,
                "note": note,
            },
        )
        await s.commit()
        if action == "blacklisted":
            await invalidate_trust_cache(redis, tenant_id, "bl")
        return incident


async def chat_uuids_for_external_ids(session, tenant_id: uuid.UUID, external_ids: list[int]) -> list[Chat]:
    """Чаты тенанта по external_chat_id (для кнопки «удалить из чатов»)."""
    rows = (await session.execute(select(Chat).where(
        Chat.tenant_id == tenant_id,
        Chat.external_chat_id.in_(external_ids),
    ))).scalars().all()
    return list(rows)
