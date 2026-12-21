"""Освобождение от модерации: боты, админы платформы, whitelist, УК и админы чата.

Сервис проверяется прямыми вызовами `is_exempt`; адаптер — только кейсом
раннего пропуска ботов по `sender.is_bot` (полный фейк сервисов не нужен:
выход происходит до них). БД — SQLite in-memory поверх настоящих моделей,
Redis — in-memory stub (как в test_adapter_mute_fallback.py).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")
pytest.importorskip("maxapi")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import max_adapter as ma  # noqa: E402
from app.db.models.region import (  # noqa: E402
    JoinBlacklist,
    RegionalWhitelist,
    UkRepresentative,
)
from app.services import joinspam  # noqa: E402
from app.services import moderation_exempt as me  # noqa: E402

TENANT = uuid.uuid4()
BOT = uuid.uuid4()
CHAT = uuid.uuid4()
EXT_CHAT = 777
USER = 501
OTHER = 502


# ── Фейки Redis / БД / логов ─────────────────────────────────────────────


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.ttls[key] = ex

    async def setex(self, key, ttl, value):
        self.store[key] = value
        self.ttls[key] = ttl

    async def delete(self, key):
        self.store.pop(key, None)
        self.ttls.pop(key, None)

    async def exists(self, key) -> int:
        return 1 if key in self.store else 0


class _BrokenRedis:
    async def get(self, key):
        raise RuntimeError("redis unavailable")

    async def set(self, key, value, ex=None):
        raise RuntimeError("redis unavailable")

    async def delete(self, key):
        raise RuntimeError("redis unavailable")


class _BoomSessionFactory:
    """БД недоступна: падаем уже на вызове фабрики."""

    def __call__(self, *args, **kwargs):
        raise RuntimeError("db down")


class _AsyncSessionOverSync:
    def __init__(self, session: Session) -> None:
        self._s = session

    async def execute(self, stmt, *args, **kwargs):
        return self._s.execute(stmt, *args, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _SessionFactory:
    def __init__(self, wl=(), reps=()) -> None:
        self.engine = create_engine("sqlite://")
        RegionalWhitelist.__table__.create(self.engine)
        JoinBlacklist.__table__.create(self.engine)
        UkRepresentative.__table__.create(self.engine)
        with Session(self.engine) as s:
            for uid in wl:
                s.add(RegionalWhitelist(tenant_id=TENANT, external_user_id=uid))
            for uid, active in reps:
                s.add(UkRepresentative(
                    tenant_id=TENANT, uk_name="УК-1",
                    external_user_id=uid, is_active=active,
                ))
            s.commit()

    def __call__(self):
        return _AsyncSessionOverSync(Session(self.engine))


class _LogRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def _record(self, name, *args, **kwargs):
        self.events.append((name, kwargs))

    def names(self) -> list[str]:
        return [n for n, _ in self.events]

    def debug(self, name, *args, **kwargs):
        self._record(name, *args, **kwargs)

    def info(self, name, *args, **kwargs):
        self._record(name, *args, **kwargs)

    def warning(self, name, *args, **kwargs):
        self._record(name, *args, **kwargs)

    def exception(self, name, *args, **kwargs):
        self._record(name, *args, **kwargs)


class _FakeBot:
    def __init__(self, admins=(), fail: bool = False) -> None:
        self.admins = list(admins)
        self.fail = fail
        self.calls = 0

    async def get_list_admin_chat(self, chat_id, marker=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("403 not an admin")
        return SimpleNamespace(
            members=[SimpleNamespace(user_id=u) for u in self.admins],
            marker=None,
        )


ROUTE = SimpleNamespace(
    tenant_id=TENANT,
    bot_id=BOT,
    chat_id=CHAT,
    external_chat_id=EXT_CHAT,
    chat_type="group",
    status="active",
)


def _run(coro):
    return asyncio.run(coro)


def _exempt(redis, **kwargs):
    params = dict(
        tenant_id=TENANT,
        chat=ROUTE,
        sender_external_id=USER,
        redis=redis,
        tenant_settings={},
    )
    params.update(kwargs)
    return _run(me.is_exempt(**params))


# ── 1. Ранний пропуск ботов в адаптере ───────────────────────────────────


class _FakeRouter:
    def __init__(self, route) -> None:
        self._route = route
        self.calls = 0

    async def resolve(self, *, external_chat_id, chat_type):
        self.calls += 1
        return self._route


def _event(is_bot: bool, text: str = "привет") -> SimpleNamespace:
    return SimpleNamespace(message=SimpleNamespace(
        text=text,
        recipient=SimpleNamespace(chat_id=EXT_CHAT, chat_type="group"),
        sender=SimpleNamespace(
            user_id=USER, first_name="Иван", last_name=None,
            username=None, is_bot=is_bot,
        ),
    ))


def _adapter() -> ma.MaxAdapter:
    a = ma.MaxAdapter.__new__(ma.MaxAdapter)
    a.bot = _FakeBot()
    a._redis = _FakeRedis()
    a._tz = __import__("datetime").timezone.utc
    a._bot_external_id = 1000
    a._bot_username = "domovoy_bot"
    a._bot_first_name = "Домовой"
    a._admin_ext_ids = set()
    return a


def test_sender_is_bot_flag():
    assert ma.MaxAdapter._sender_is_bot(_event(True)) is True
    assert ma.MaxAdapter._sender_is_bot(_event(False)) is False
    assert ma.MaxAdapter._sender_is_bot(SimpleNamespace(message=None)) is False


def test_bot_message_skipped_before_moderation(monkeypatch):
    log = _LogRecorder()
    monkeypatch.setattr(ma, "log", log)
    a = _adapter()
    a._router = _FakeRouter(ROUTE)

    _run(a._handle_message_created(_event(True)))

    assert "moderation.skip_bot" in log.names()
    assert "moderation.exempt" not in log.names()
    assert "max.skip.chat_not_active" not in log.names()
    skip = log.events[[n for n in log.names()].index("moderation.skip_bot")][1]
    assert skip["user_id"] == USER
    assert skip["chat_id"] == EXT_CHAT


def test_human_message_not_skipped_as_bot(monkeypatch):
    log = _LogRecorder()
    monkeypatch.setattr(ma, "log", log)
    # Redis/модерация недоступны: после гейта пользователь уйдёт в модерацию,
    # но лога moderation.skip_bot быть не должно.
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", _BoomSessionFactory())
    a = _adapter()
    a._router = _FakeRouter(ROUTE)
    a._phishing = SimpleNamespace(
        ensure_loaded=_noop, find_matches=lambda text, words: [],
        record_and_sanction=_noop_sanction,
    )
    a._moderation = SimpleNamespace(ensure_loaded=_noop, find_matches=lambda t, w: [])
    a._emergency = SimpleNamespace(ensure_loaded=_noop)

    _run(a._handle_message_created(_event(False)))

    assert "moderation.skip_bot" not in log.names()


async def _noop(*args, **kwargs):
    return SimpleNamespace(
        words=(), topics=(), patterns=(), policy=None,
        contacts_for=lambda bot_id: None,
    )


async def _noop_sanction(**kwargs):
    return False


# ── 2. Гейт: админ платформы и whitelist ─────────────────────────────────


def test_admin_platform_is_exempt():
    assert _exempt(_FakeRedis(), admin_ids={USER}) == "admin"
    assert _exempt(_FakeRedis(), admin_ids={OTHER}) is None


def test_whitelist_from_cache_is_exempt():
    redis = _FakeRedis()
    redis.store[joinspam.trust_cache_key("wl", TENANT)] = json.dumps([USER])
    redis.store[joinspam.trust_cache_key("bl", TENANT)] = json.dumps([])
    assert _exempt(redis) == "whitelist"

    redis.store[joinspam.trust_cache_key("wl", TENANT)] = json.dumps([OTHER])
    assert _exempt(redis) is None


def test_no_sender_id_is_not_exempt():
    assert _exempt(_FakeRedis(), sender_external_id=None) is None


# ── 3. Представители УК ──────────────────────────────────────────────────


def test_uk_rep_from_cache(monkeypatch):
    redis = _FakeRedis()
    redis.store[me.ukrep_cache_key(TENANT)] = json.dumps([USER])
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    assert _exempt(redis) == "uk_rep"


def test_uk_rep_loaded_from_db_and_cached(monkeypatch):
    factory = _SessionFactory(reps=[(USER, True), (OTHER, False)])
    monkeypatch.setattr(me, "AsyncSessionLocal", factory)
    redis = _FakeRedis()

    assert _exempt(redis) == "uk_rep"
    assert json.loads(redis.store[me.ukrep_cache_key(TENANT)]) == [USER]
    assert redis.ttls[me.ukrep_cache_key(TENANT)] == me.UKREP_TTL_SECONDS


def test_inactive_uk_rep_not_exempt(monkeypatch):
    monkeypatch.setattr(me, "AsyncSessionLocal", _SessionFactory(reps=[(USER, False)]))
    assert _exempt(_FakeRedis()) is None


def test_uk_rep_disabled_by_settings(monkeypatch):
    redis = _FakeRedis()
    redis.store[me.ukrep_cache_key(TENANT)] = json.dumps([USER])
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    assert _exempt(
        redis, tenant_settings={"moderation_skip_uk_reps": False}
    ) is None


def test_invalidate_ukrep_cache_removes_key():
    redis = _FakeRedis()
    redis.store[me.ukrep_cache_key(TENANT)] = "[]"
    _run(me.invalidate_ukrep_cache(redis, TENANT))
    assert me.ukrep_cache_key(TENANT) not in redis.store


def test_invalidate_ukrep_cache_survives_redis_down():
    _run(me.invalidate_ukrep_cache(_BrokenRedis(), TENANT))


# ── 4. Админы чата ───────────────────────────────────────────────────────


def _empty_ukrep_cache(redis: _FakeRedis) -> None:
    redis.store[me.ukrep_cache_key(TENANT)] = json.dumps([])


def test_chat_admin_from_cache_skips_api(monkeypatch):
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    redis = _FakeRedis()
    _empty_ukrep_cache(redis)
    redis.store[me.chat_admins_cache_key(TENANT, EXT_CHAT)] = json.dumps([USER])
    bot = _FakeBot(admins=[OTHER])

    assert _exempt(redis, bot=bot) == "chat_admin"
    assert bot.calls == 0


def test_chat_admin_fetched_from_api_and_cached(monkeypatch):
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    redis = _FakeRedis()
    _empty_ukrep_cache(redis)
    bot = _FakeBot(admins=[USER])

    assert _exempt(redis, bot=bot) == "chat_admin"
    assert bot.calls == 1
    assert json.loads(redis.store[me.chat_admins_cache_key(TENANT, EXT_CHAT)]) == [USER]
    assert redis.ttls[me.chat_admins_cache_key(TENANT, EXT_CHAT)] == me.CHAT_ADMINS_TTL_SECONDS


def test_chat_admin_settings_off(monkeypatch):
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    redis = _FakeRedis()
    _empty_ukrep_cache(redis)
    redis.store[me.chat_admins_cache_key(TENANT, EXT_CHAT)] = json.dumps([USER])
    bot = _FakeBot(admins=[USER])

    assert _exempt(
        redis, bot=bot, tenant_settings={"moderation_skip_chat_admins": False}
    ) is None


def test_chat_admin_api_error_does_not_exempt(monkeypatch):
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    redis = _FakeRedis()
    _empty_ukrep_cache(redis)

    assert _exempt(redis, bot=_FakeBot(fail=True)) is None


def test_dialog_does_not_call_chat_admins(monkeypatch):
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    redis = _FakeRedis()
    _empty_ukrep_cache(redis)
    bot = _FakeBot(admins=[USER])
    dialog = SimpleNamespace(**{**vars(ROUTE), "chat_type": "dialog"})

    assert _exempt(redis, bot=bot, chat=dialog) is None
    assert bot.calls == 0


# ── 5. Отказоустойчивость ────────────────────────────────────────────────


def test_redis_down_falls_back_to_db(monkeypatch):
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", _SessionFactory(wl=[USER]))
    assert _exempt(_BrokenRedis()) == "whitelist"


def test_db_down_does_not_exempt(monkeypatch):
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", _BoomSessionFactory())
    monkeypatch.setattr(me, "AsyncSessionLocal", _BoomSessionFactory())
    assert _exempt(_FakeRedis()) is None


def test_settings_defaults():
    assert me.get_exempt_settings(None) == (True, True)
    assert me.get_exempt_settings({}) == (True, True)
    assert me.get_exempt_settings({
        "moderation_skip_chat_admins": False,
        "moderation_skip_uk_reps": False,
    }) == (False, False)
