"""Маршрутизация события MAX → (tenant, bot, chat).

PoC: один MaxAdapter обслуживает одного бота → tenant_id и bot_id известны
сразу после старта (находим строку Bot в БД по `bot_external_id`).
Chat создаётся на лету (auto-discovery): если приходит событие из чата,
которого ещё нет в БД — добавляем (привязан к нашему боту/тенанту).

`status` чата:
- `pending` — групповой чат, ждёт одобрения tenant_admin/superadmin
- `active`  — личный диалог или одобренный чат
- `disabled` — отключён администратором

Авто-discovery: для `chat_type='dialog'` сразу `active`; для `chat`/`channel`
— `pending`. Поднимать чат в `active` — через API одобрения.

Кэш маршрутов: позитивный `resolve()` кладётся в Redis на
`settings.route_cache_ttl_sec` (ключ `route:resolve:{bot_id}:{external_chat_id}`),
поэтому горячий путь «событие → чат» не ходит в БД на каждое сообщение.
Смена статуса/названия (approve/disable в API, `update_title`) ключ
инвалидирует, так что UI-изменения применяются без рестарта web.
Ошибки Redis не фатальны: кэш — оптимизация, при сбое `resolve()` идёт в БД.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.db.models.core import Bot, Chat
from app.db.session import AsyncSessionLocal

log = structlog.get_logger()

ROUTE_CACHE_PREFIX = "route:resolve:"


def _cache_key(bot_id: uuid.UUID | str, external_chat_id: int) -> str:
    return f"{ROUTE_CACHE_PREFIX}{bot_id}:{external_chat_id}"


def _new_redis() -> Redis | None:
    """Redis-клиент для кэша; None — не сконфигурирован/не создался."""
    try:
        return Redis.from_url(settings.redis_url, decode_responses=True)
    except Exception as exc:
        log.error("routing.redis_init_failed", error=str(exc))
        return None


async def invalidate_route_cache(
    *, bot_id: uuid.UUID | str, external_chat_id: int, redis: Redis | None = None
) -> None:
    """Сбросить кэш маршрута (approve/disable/смена title). Fail-open."""
    own = redis is None
    if own:
        redis = _new_redis()
    if redis is None:
        return
    try:
        await redis.delete(_cache_key(bot_id, external_chat_id))
    except Exception as exc:
        log.warning("routing.cache_unavailable", op="delete", error=str(exc))
    finally:
        if own:
            try:
                await redis.aclose()
            except Exception:
                pass


@dataclass
class Route:
    tenant_id: uuid.UUID
    bot_id: uuid.UUID
    chat_id: uuid.UUID
    external_chat_id: int
    chat_type: str
    title: str | None
    status: str


class RouteResolver:
    """Связывает входящий event с записями БД."""

    def __init__(self, *, bot_external_id: int, redis: Redis | None = None):
        self._bot_external_id = bot_external_id
        self._tenant_id: uuid.UUID | None = None
        self._bot_id: uuid.UUID | None = None
        self._redis = redis
        self._redis_ready = redis is not None

    async def _redis_client(self) -> Redis | None:
        """Ленивый клиент кэша; создаётся при первом обращении."""
        if not self._redis_ready:
            self._redis_ready = True
            self._redis = _new_redis()
        return self._redis

    async def _load_cached(self, external_chat_id: int) -> Route | None:
        redis = await self._redis_client()
        if redis is None:
            return None
        try:
            raw = await redis.get(_cache_key(self._bot_id, external_chat_id))
        except Exception as exc:
            log.warning("routing.cache_unavailable", op="get", error=str(exc))
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return Route(
                tenant_id=uuid.UUID(data["tenant_id"]),
                bot_id=uuid.UUID(data["bot_id"]),
                chat_id=uuid.UUID(data["chat_id"]),
                external_chat_id=int(data["external_chat_id"]),
                chat_type=data["chat_type"],
                title=data.get("title"),
                status=data["status"],
            )
        except Exception as exc:
            log.warning("routing.cache_decode_failed", error=str(exc))
            return None

    async def _store_cached(self, route: Route) -> None:
        redis = await self._redis_client()
        if redis is None:
            return
        payload = {
            "tenant_id": str(route.tenant_id),
            "bot_id": str(route.bot_id),
            "chat_id": str(route.chat_id),
            "external_chat_id": route.external_chat_id,
            "chat_type": route.chat_type,
            "title": route.title,
            "status": route.status,
        }
        try:
            await redis.set(
                _cache_key(route.bot_id, route.external_chat_id),
                json.dumps(payload, ensure_ascii=False),
                ex=settings.route_cache_ttl_sec,
            )
        except Exception as exc:
            log.warning("routing.cache_unavailable", op="set", error=str(exc))

    async def _invalidate_cached(self, external_chat_id: int) -> None:
        redis = await self._redis_client()
        if redis is None:
            return
        try:
            await redis.delete(_cache_key(self._bot_id, external_chat_id))
        except Exception as exc:
            log.warning("routing.cache_unavailable", op="delete", error=str(exc))

    async def init(self) -> None:
        async with AsyncSessionLocal() as s:
            bot = (
                await s.execute(
                    select(Bot).where(Bot.bot_external_id == self._bot_external_id)
                )
            ).scalar_one_or_none()
            if bot is None:
                raise RuntimeError(
                    f"Bot with bot_external_id={self._bot_external_id} not found in DB. "
                    f"Run seed_demo first."
                )
            self._tenant_id = bot.tenant_id
            self._bot_id = bot.id

            count = (
                await s.execute(select(Chat.id).where(Chat.bot_id == bot.id))
            ).scalars().all()
        log.info(
            "routing.initialized",
            tenant_id=str(self._tenant_id),
            bot_id=str(self._bot_id),
            known_chats=len(count),
        )

    @property
    def tenant_id(self) -> uuid.UUID:
        assert self._tenant_id is not None, "RouteResolver not initialized"
        return self._tenant_id

    @property
    def bot_id(self) -> uuid.UUID:
        assert self._bot_id is not None, "RouteResolver not initialized"
        return self._bot_id

    @staticmethod
    def _default_status_for(chat_type: str | None) -> str:
        """Личные диалоги — active по умолчанию; групповые — pending."""
        if (chat_type or "").lower() == "dialog":
            return "active"
        return "pending"

    async def resolve(
        self,
        *,
        external_chat_id: int,
        chat_type: str | None = None,
        title: str | None = None,
    ) -> Route:
        """Найти чат в БД или создать (auto-discovery).

        Если в `title` приехало что-то новое, а в БД был пусто/другое — обновим.
        Статус НЕ меняем при resolve — он управляется через API одобрения.
        Позитивный результат кладётся в Redis-кэш на несколько десятков секунд.
        """
        assert self._tenant_id is not None and self._bot_id is not None
        cached = await self._load_cached(external_chat_id)
        if cached is not None:
            return cached
        async with AsyncSessionLocal() as s:
            async with s.begin():
                chat = (
                    await s.execute(
                        select(Chat).where(
                            Chat.bot_id == self._bot_id,
                            Chat.external_chat_id == external_chat_id,
                        )
                    )
                ).scalar_one_or_none()
                created = False
                if chat is None:
                    # Гонка auto-register: два воркера могут одновременно не найти
                    # чат. on_conflict_do_nothing по uq_chats_bot_extid вместо
                    # падения на IntegrityError; проигравший перечитывает строку.
                    new_id = (
                        await s.execute(
                            pg_insert(Chat)
                            .values(
                                id=uuid.uuid4(),
                                tenant_id=self._tenant_id,
                                bot_id=self._bot_id,
                                external_chat_id=external_chat_id,
                                chat_type=chat_type or "dialog",
                                title=title,
                                is_active=True,
                                status=self._default_status_for(chat_type),
                                joined_at=datetime.now(tz=timezone.utc),
                                settings={},
                            )
                            .on_conflict_do_nothing(constraint="uq_chats_bot_extid")
                            .returning(Chat.id)
                        )
                    ).scalar_one_or_none()
                    created = new_id is not None
                    # Перечитываем всегда: при конфликте строка чужая, но актуальная.
                    chat = (
                        await s.execute(
                            select(Chat).where(
                                Chat.bot_id == self._bot_id,
                                Chat.external_chat_id == external_chat_id,
                            )
                        )
                    ).scalar_one()
                if not created:
                    # Обновим title, если приехал и отличается
                    if title and title != chat.title:
                        chat.title = title
                route = Route(
                    tenant_id=chat.tenant_id,
                    bot_id=chat.bot_id,
                    chat_id=chat.id,
                    external_chat_id=chat.external_chat_id,
                    chat_type=chat.chat_type,
                    title=chat.title,
                    status=chat.status,
                )
        if created:
            log.info(
                "routing.chat.auto_registered",
                external_chat_id=external_chat_id,
                chat_id=str(route.chat_id),
                chat_type=route.chat_type,
                status=route.status,
                title=route.title,
            )
        await self._store_cached(route)
        return route

    async def update_title(self, *, external_chat_id: int, title: str) -> None:
        """Обновить title по chat_title_changed."""
        assert self._bot_id is not None
        async with AsyncSessionLocal() as s:
            async with s.begin():
                chat = (
                    await s.execute(
                        select(Chat).where(
                            Chat.bot_id == self._bot_id,
                            Chat.external_chat_id == external_chat_id,
                        )
                    )
                ).scalar_one_or_none()
                if chat is None:
                    log.warning(
                        "routing.update_title.chat_not_found",
                        external_chat_id=external_chat_id,
                    )
                    return
                chat.title = title
        await self._invalidate_cached(external_chat_id)
        log.info("routing.chat.title_updated", external_chat_id=external_chat_id, title=title)
