"""Освобождение от модерации: операторы, боты и доверенные участники.

Кого не модерируем и не считаем нарушителем (порядок проверки фиксирован):

1. `admin` — внешний id из `ADMIN_EXTERNAL_USER_IDS` платформы;
2. `whitelist` — `RegionalWhitelist` тенанта (тот же кэш, что у joinspam);
3. `uk_rep` — активный `UkRepresentative` (сотрудник УК), Redis-кэш 60с;
4. `chat_admin` — администратор чата по данным MAX API, кэш 5 мин.

Опции тенанта (`tenants.settings`): `moderation_skip_chat_admins` (деф. true),
`moderation_skip_uk_reps` (деф. true).

Отказоустойчивость:
- Redis недоступен — читаем БД (fail-open на кэш);
- БД недоступна — НЕ пропускаем (fail-closed), только warning;
- ошибка MAX API при чтении админов чата — не пропускаем, warning.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import structlog
from redis.asyncio import Redis
from sqlalchemy import select

from app.db.models.core import Tenant
from app.db.models.region import UkRepresentative
from app.db.session import AsyncSessionLocal
from app.services.joinspam import load_whitelist_ids

log = structlog.get_logger()

UKREP_TTL_SECONDS = 60
CHAT_ADMINS_TTL_SECONDS = 300
MAX_ADMIN_PAGES = 20


def ukrep_cache_key(tenant_id: uuid.UUID) -> str:
    return f"moderexempt:ukrep:{tenant_id}"


def chat_admins_cache_key(tenant_id: uuid.UUID, external_chat_id: int) -> str:
    return f"moderexempt:chatadmins:{tenant_id}:{external_chat_id}"


def get_exempt_settings(tenant_settings: dict | None) -> tuple[bool, bool]:
    """(skip_chat_admins, skip_uk_reps) из `tenants.settings` с дефолтами."""
    s = tenant_settings or {}
    return (
        bool(s.get("moderation_skip_chat_admins", True)),
        bool(s.get("moderation_skip_uk_reps", True)),
    )


async def invalidate_ukrep_cache(redis: Redis | None, tenant_id: uuid.UUID) -> None:
    """Сбросить кэш представителей УК после CRUD (best effort)."""
    if redis is None:
        return
    try:
        await redis.delete(ukrep_cache_key(tenant_id))
    except Exception as exc:
        log.warning(
            "moderation_exempt.cache_invalidate_failed",
            tenant_id=str(tenant_id), error=str(exc),
        )


def _decode_ids(raw: Any) -> set[int] | None:
    if raw is None:
        return None
    try:
        return {int(x) for x in json.loads(raw)}
    except (TypeError, ValueError):
        return None


async def _cache_get_ids(redis: Redis | None, key: str) -> set[int] | None:
    if redis is None:
        return None
    try:
        return _decode_ids(await redis.get(key))
    except Exception as exc:
        log.warning("moderation_exempt.cache_read_failed", key=key, error=str(exc))
        return None


async def _cache_set_ids(redis: Redis | None, key: str, ids: set[int], ttl: int) -> None:
    if redis is None:
        return
    try:
        await redis.set(key, json.dumps(sorted(ids)), ex=ttl)
    except Exception as exc:
        log.warning("moderation_exempt.cache_write_failed", key=key, error=str(exc))


async def _load_tenant_settings(tenant_id: uuid.UUID) -> dict:
    async with AsyncSessionLocal() as s:
        return await _read_settings(s, tenant_id)


async def _read_settings(session: Any, tenant_id: uuid.UUID) -> dict:
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    return (tenant.settings or {}) if tenant is not None else {}


async def _load_ukrep_ids(redis: Redis | None, tenant_id: uuid.UUID) -> set[int] | None:
    """Активные представители УК: кэш → БД → прогрев. None — БД недоступна."""
    key = ukrep_cache_key(tenant_id)
    cached = await _cache_get_ids(redis, key)
    if cached is not None:
        return cached
    try:
        async with AsyncSessionLocal() as s:
            rows = (
                await s.execute(
                    select(UkRepresentative.external_user_id).where(
                        UkRepresentative.tenant_id == tenant_id,
                        UkRepresentative.is_active.is_(True),
                    )
                )
            ).scalars().all()
    except Exception as exc:
        log.warning(
            "moderation_exempt.ukrep_load_failed",
            tenant_id=str(tenant_id), error=str(exc),
        )
        return None
    ids = {int(x) for x in rows}
    await _cache_set_ids(redis, key, ids, UKREP_TTL_SECONDS)
    return ids


async def _fetch_chat_admin_ids(bot: Any, external_chat_id: int) -> set[int] | None:
    """Админы чата по MAX API (с обходом страниц). None — ошибка API."""
    ids: set[int] = set()
    marker: int | None = None
    seen_markers: set[int] = set()
    try:
        for _ in range(MAX_ADMIN_PAGES):
            page = await bot.get_list_admin_chat(chat_id=external_chat_id, marker=marker)
            for member in getattr(page, "members", None) or []:
                uid = getattr(member, "user_id", None)
                if uid is not None:
                    ids.add(int(uid))
            marker = getattr(page, "marker", None)
            if marker is None or marker in seen_markers:
                break
            seen_markers.add(marker)
    except Exception as exc:
        log.warning(
            "moderation_exempt.chat_admins_fetch_failed",
            chat_id=external_chat_id, error=str(exc),
        )
        return None
    return ids


async def _load_chat_admin_ids(
    redis: Redis | None,
    tenant_id: uuid.UUID,
    external_chat_id: int,
    bot: Any,
) -> set[int] | None:
    key = chat_admins_cache_key(tenant_id, external_chat_id)
    cached = await _cache_get_ids(redis, key)
    if cached is not None:
        return cached
    ids = await _fetch_chat_admin_ids(bot, external_chat_id)
    if ids is not None:
        await _cache_set_ids(redis, key, ids, CHAT_ADMINS_TTL_SECONDS)
    return ids


async def is_exempt(
    *,
    tenant_id: uuid.UUID,
    chat: Any = None,
    sender_external_id: int | None = None,
    redis: Redis | None = None,
    bot: Any = None,
    admin_ids: set[int] | None = None,
    tenant_settings: dict | None = None,
    session: Any = None,
) -> str | None:
    """Причина освобождения от модерации или None.

    `chat` — объект с `external_chat_id` и `chat_type` (Route/Chat).
    `tenant_settings` — можно передать готовый `tenants.settings`; иначе
    читается из БД (или из переданной `session`).
    """
    if sender_external_id is None:
        return None

    if admin_ids and sender_external_id in admin_ids:
        return "admin"

    try:
        whitelist = await load_whitelist_ids(redis, tenant_id)
    except Exception as exc:
        log.warning(
            "moderation_exempt.whitelist_load_failed",
            tenant_id=str(tenant_id), error=str(exc),
        )
        whitelist = set()

    if sender_external_id in whitelist:
        return "whitelist"

    if tenant_settings is None:
        try:
            if session is not None:
                tenant_settings = await _read_settings(session, tenant_id)
            else:
                tenant_settings = await _load_tenant_settings(tenant_id)
        except Exception as exc:
            log.warning(
                "moderation_exempt.settings_load_failed",
                tenant_id=str(tenant_id), error=str(exc),
            )
            tenant_settings = {}

    skip_chat_admins, skip_uk_reps = get_exempt_settings(tenant_settings)

    if skip_uk_reps:
        ukrep_ids = await _load_ukrep_ids(redis, tenant_id)
        if ukrep_ids and sender_external_id in ukrep_ids:
            return "uk_rep"

    chat_type = getattr(chat, "chat_type", None)
    external_chat_id = getattr(chat, "external_chat_id", None)
    if (
        skip_chat_admins
        and bot is not None
        and external_chat_id is not None
        and chat_type != "dialog"
    ):
        admin_chat_ids = await _load_chat_admin_ids(
            redis, tenant_id, int(external_chat_id), bot
        )
        if admin_chat_ids and sender_external_id in admin_chat_ids:
            return "chat_admin"

    return None
