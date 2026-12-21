"""Redis-кэш позитивного resolve маршрута чата.

Проверяется:
- повторный resolve идёт из кэша и не трогает БД;
- инвалидация удаляет ключ (модульная invalidate_route_cache и update_title);
- ошибки Redis fail-open: resolve идёт в БД и не падает;
- битый JSON в кэше трактуется как промах.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("redis")

from app.config import settings  # noqa: E402
from app.services import routing  # noqa: E402
from app.services.routing import (  # noqa: E402
    ROUTE_CACHE_PREFIX,
    RouteResolver,
    _cache_key,
    invalidate_route_cache,
)


BOT_EXTERNAL_ID = 7
EXTERNAL_CHAT_ID = 100500


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expires: dict[str, int | None] = {}
        self.deleted: list[str] = []
        self.closed = False

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.expires[key] = ex
        return True

    async def delete(self, key):
        self.deleted.append(key)
        existed = key in self.store
        self.store.pop(key, None)
        return 1 if existed else 0

    async def aclose(self):
        self.closed = True


class _BrokenRedis:
    async def get(self, key):
        raise RuntimeError("redis down")

    async def set(self, key, value, ex=None):
        raise RuntimeError("redis down")

    async def delete(self, key):
        raise RuntimeError("redis down")

    async def aclose(self):
        raise RuntimeError("redis down")


class _FakeResult:
    def __init__(self, value) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, chat) -> None:
        self._chat = chat
        self.added: list[object] = []
        self.flush_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def begin(self):
        return _FakeTx()

    async def execute(self, stmt):
        return _FakeResult(self._chat)

    def add(self, obj):
        self.added.append(obj)
        obj.id = uuid.uuid4()

    async def flush(self):
        self.flush_calls += 1


def _make_chat(
    *,
    tenant_id: uuid.UUID,
    bot_id: uuid.UUID,
    external_chat_id: int = EXTERNAL_CHAT_ID,
    chat_type: str = "group",
    title: str = "Тестовый чат",
    status: str = "active",
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        bot_id=bot_id,
        external_chat_id=external_chat_id,
        chat_type=chat_type,
        title=title,
        status=status,
    )


def _resolver(redis) -> RouteResolver:
    resolver = RouteResolver(bot_external_id=BOT_EXTERNAL_ID, redis=redis)
    resolver._tenant_id = uuid.uuid4()
    resolver._bot_id = uuid.uuid4()
    return resolver


def _patch_session(monkeypatch, chat, counter: list[int]):
    def factory():
        counter.append(1)
        return _FakeSession(chat)

    monkeypatch.setattr(routing, "AsyncSessionLocal", factory)


async def _case_second_resolve_hits_cache(monkeypatch):
    chat = _make_chat(tenant_id=uuid.uuid4(), bot_id=uuid.uuid4())
    resolver = _resolver(_FakeRedis())
    chat.tenant_id = resolver._tenant_id
    chat.bot_id = resolver._bot_id

    calls: list[int] = []
    _patch_session(monkeypatch, chat, calls)

    first = await resolver.resolve(external_chat_id=EXTERNAL_CHAT_ID, chat_type="group")
    second = await resolver.resolve(external_chat_id=EXTERNAL_CHAT_ID, chat_type="group")

    assert calls == [1], "второй resolve должен обойтись без БД"
    assert first.chat_id == chat.id
    assert second.chat_id == chat.id
    assert second.title == first.title
    assert second.status == "active"

    key = _cache_key(resolver._bot_id, EXTERNAL_CHAT_ID)
    assert key.startswith(ROUTE_CACHE_PREFIX)
    assert json.loads(resolver._redis.store[key])["chat_id"] == str(chat.id)
    assert resolver._redis.expires[key] == settings.route_cache_ttl_sec


def test_second_resolve_hits_cache(monkeypatch):
    asyncio.run(_case_second_resolve_hits_cache(monkeypatch))


async def _case_invalidate_route_cache_removes_key():
    bot_id = uuid.uuid4()
    redis = _FakeRedis()
    key = _cache_key(bot_id, EXTERNAL_CHAT_ID)
    redis.store[key] = "{}"

    await invalidate_route_cache(
        bot_id=bot_id, external_chat_id=EXTERNAL_CHAT_ID, redis=redis
    )

    assert key in redis.deleted
    assert key not in redis.store
    assert redis.closed is False, "переданный извне клиент не закрываем"


def test_invalidate_route_cache_removes_key():
    asyncio.run(_case_invalidate_route_cache_removes_key())


async def _case_update_title_invalidates_cache(monkeypatch):
    chat = _make_chat(tenant_id=uuid.uuid4(), bot_id=uuid.uuid4())
    resolver = _resolver(_FakeRedis())
    chat.tenant_id = resolver._tenant_id
    chat.bot_id = resolver._bot_id

    calls: list[int] = []
    _patch_session(monkeypatch, chat, calls)

    await resolver.update_title(external_chat_id=EXTERNAL_CHAT_ID, title="Новое имя")

    key = _cache_key(resolver._bot_id, EXTERNAL_CHAT_ID)
    assert key in resolver._redis.deleted
    assert chat.title == "Новое имя"


def test_update_title_invalidates_cache(monkeypatch):
    asyncio.run(_case_update_title_invalidates_cache(monkeypatch))


async def _case_broken_redis_falls_back_to_db(monkeypatch):
    chat = _make_chat(tenant_id=uuid.uuid4(), bot_id=uuid.uuid4())
    resolver = _resolver(_BrokenRedis())
    chat.tenant_id = resolver._tenant_id
    chat.bot_id = resolver._bot_id

    calls: list[int] = []
    _patch_session(monkeypatch, chat, calls)

    route = await resolver.resolve(external_chat_id=EXTERNAL_CHAT_ID, chat_type="group")

    assert route.chat_id == chat.id
    assert calls == [1]

    await invalidate_route_cache(
        bot_id=resolver._bot_id,
        external_chat_id=EXTERNAL_CHAT_ID,
        redis=_BrokenRedis(),
    )


def test_broken_redis_falls_back_to_db(monkeypatch):
    asyncio.run(_case_broken_redis_falls_back_to_db(monkeypatch))


async def _case_corrupted_cache_entry_is_miss(monkeypatch):
    chat = _make_chat(tenant_id=uuid.uuid4(), bot_id=uuid.uuid4())
    redis = _FakeRedis()
    resolver = _resolver(redis)
    chat.tenant_id = resolver._tenant_id
    chat.bot_id = resolver._bot_id

    key = _cache_key(resolver._bot_id, EXTERNAL_CHAT_ID)
    redis.store[key] = "{not-json"

    calls: list[int] = []
    _patch_session(monkeypatch, chat, calls)

    route = await resolver.resolve(external_chat_id=EXTERNAL_CHAT_ID, chat_type="group")

    assert route.chat_id == chat.id
    assert calls == [1], "битый кэш не должен обслуживать запрос"
    assert json.loads(redis.store[key])["chat_id"] == str(chat.id)


def test_corrupted_cache_entry_is_miss(monkeypatch):
    asyncio.run(_case_corrupted_cache_entry_is_miss(monkeypatch))


async def _case_no_redis_still_resolves(monkeypatch):
    chat = _make_chat(tenant_id=uuid.uuid4(), bot_id=uuid.uuid4())
    resolver = RouteResolver(bot_external_id=BOT_EXTERNAL_ID, redis=None)
    resolver._tenant_id = uuid.uuid4()
    resolver._bot_id = uuid.uuid4()
    chat.tenant_id = resolver._tenant_id
    chat.bot_id = resolver._bot_id

    monkeypatch.setattr(routing, "_new_redis", lambda: None)
    calls: list[int] = []
    _patch_session(monkeypatch, chat, calls)

    route = await resolver.resolve(external_chat_id=EXTERNAL_CHAT_ID, chat_type="group")

    assert route.chat_id == chat.id
    assert calls == [1]
    assert resolver._redis is None


def test_no_redis_still_resolves(monkeypatch):
    asyncio.run(_case_no_redis_still_resolves(monkeypatch))
