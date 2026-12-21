"""Ядро модерации: дедуп без mid и DB-фолбэк soft-mute (адаптер MAX).

1. Пустой `external_message_id` заменяется сгенерированным uuid в обеих
   ветках (профан и emergency) — иначе unique-индексы `uq_violation_chat_msg`
   / `uq_emtriggerlog_chat_msg_topic` схлопывают все следующие сообщения
   без mid в «дубль webhook», и санкция/аварийный ответ теряются молча.
2. Pre-check soft-mute: positive-ключ Redis → negative-кэш (60с) → БД
   (`active_mute_clause`) с прогревом ключа; ошибка Redis — fail-open.

БД — SQLite in-memory поверх настоящей модели `MuteState` (как
test_mute_semantics.py), Redis — in-memory stub (как test_p2_region.py).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")
pytest.importorskip("maxapi")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import max_adapter as ma  # noqa: E402
from app.db.models.moderation import CounterPeriod, MuteState  # noqa: E402
from app.services.moderation_db import SanctionResult  # noqa: E402

TENANT = uuid.uuid4()
BOT = uuid.uuid4()
CHAT = uuid.uuid4()
EXT_CHAT = 777
USER = 501


def _mute(**kwargs) -> MuteState:
    base = {
        "tenant_id": TENANT, "chat_id": CHAT, "external_user_id": USER,
        "lifetime_count": 0, "month_count": 0, "week_count": 0,
    }
    base.update(kwargs)
    return MuteState(**base)


# ── Фейки адаптера ───────────────────────────────────────────────────────


class _FakeMessage:
    def __init__(self, text: str, mid: str | None = None):
        self.text = text
        self.body = SimpleNamespace(mid=mid) if mid is not None else None
        self.recipient = SimpleNamespace(chat_id=EXT_CHAT, chat_type="group")
        self.sender = SimpleNamespace(
            user_id=USER, first_name="Иван", last_name=None, username=None
        )
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


def _event(text: str, mid: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(message=_FakeMessage(text, mid=mid))


ROUTE = SimpleNamespace(
    tenant_id=TENANT,
    bot_id=BOT,
    chat_id=CHAT,
    external_chat_id=EXT_CHAT,
    chat_type="group",
    status="pending",
)


def _adapter(redis=None) -> ma.MaxAdapter:
    """Инстанс без __init__: не поднимает MAX-бота и Redis-клиент."""
    a = ma.MaxAdapter.__new__(ma.MaxAdapter)
    a._redis = redis
    a._tz = timezone.utc
    a._bot_external_id = 1000
    a._bot_username = "domovoy_bot"
    a._bot_first_name = "Домовой"
    return a


# ── 1. Пустой mid → сгенерированный uuid ─────────────────────────────────


def test_mid_or_generated_keeps_real_mid():
    assert ma.MaxAdapter._mid_or_generated(_event("привет", mid="mid-42")) == "mid-42"


def test_mid_or_generated_fills_empty_mid_with_unique_uuid():
    first = ma.MaxAdapter._mid_or_generated(_event("привет"))
    second = ma.MaxAdapter._mid_or_generated(_event("привет"))
    assert uuid.UUID(first)
    assert uuid.UUID(second)
    assert first != second


class _FakeModeration:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def ensure_loaded(self, tenant_id):
        return SimpleNamespace(
            words=("дурак",),
            policy=SimpleNamespace(
                active=True, shadow_mode=False, mute_scale={},
                period=CounterPeriod.week,
            ),
        )

    def find_matches(self, text, words):
        return ["дурак"]

    async def record_and_sanction(self, **kwargs):
        self.calls.append(kwargs)
        # shadow — санкций и сообщений нет, тест смотрит только на mid.
        return SanctionResult(
            level=0, action="shadow", mute_until=None, duration_minutes=None
        )


def test_moderate_generates_mid_when_missing():
    a = _adapter()
    a._moderation = _FakeModeration()
    assert asyncio.run(a._maybe_moderate(_event("ты дурак"), "ты дурак", ROUTE, USER))
    mid = a._moderation.calls[0]["external_message_id"]
    assert uuid.UUID(mid)


def test_moderate_passes_real_mid_through():
    a = _adapter()
    a._moderation = _FakeModeration()
    assert asyncio.run(
        a._maybe_moderate(_event("ты дурак", mid="mid-7"), "ты дурак", ROUTE, USER)
    )
    assert a._moderation.calls[0]["external_message_id"] == "mid-7"


class _FakeEmergency:
    """`record_log` возвращает False → «дубль webhook», ответ не отправляется."""

    def __init__(self) -> None:
        self.topic = SimpleNamespace(
            id=uuid.uuid4(), name="Пожар", response_template="т", cooldown_seconds=60,
        )
        self.calls: list[dict] = []

    async def ensure_loaded(self, tenant_id):
        return SimpleNamespace(topics=(self.topic,), contacts_for=lambda bot_id: None)

    def find_topic(self, text, local_time, cache):
        return self.topic, SimpleNamespace(phrase="пожар")

    async def record_log(self, **kwargs):
        self.calls.append(kwargs)
        return False


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    async def exists(self, key) -> int:
        return 1 if key in self.store else 0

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


def test_emergency_generates_mid_when_missing():
    a = _adapter(redis=_FakeRedis())
    a._emergency = _FakeEmergency()
    assert asyncio.run(a._maybe_emergency(_event("пожар!"), "пожар!", ROUTE, USER))
    mid = a._emergency.calls[0]["source_message_id"]
    assert uuid.UUID(mid)


def test_emergency_passes_real_mid_through():
    a = _adapter(redis=_FakeRedis())
    a._emergency = _FakeEmergency()
    assert asyncio.run(
        a._maybe_emergency(_event("пожар!", mid="mid-9"), "пожар!", ROUTE, USER)
    )
    assert a._emergency.calls[0]["source_message_id"] == "mid-9"


# ── 2. DB-фолбэк soft-mute ───────────────────────────────────────────────


class _AsyncSessionOverSync:
    """async-фасад над sync Session — как в test_mute_semantics.py."""

    def __init__(self, session: Session) -> None:
        self._s = session

    async def execute(self, stmt, *args, **kwargs):
        return self._s.execute(stmt, *args, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _SessionFactory:
    """Замена `AsyncSessionLocal`: SQLite in-memory + счётчик открытий."""

    def __init__(self, rows: tuple[MuteState, ...] = ()) -> None:
        self.engine = create_engine("sqlite://")
        MuteState.__table__.create(self.engine)
        if rows:
            with Session(self.engine) as s:
                s.add_all(rows)
                s.commit()
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return _AsyncSessionOverSync(Session(self.engine))


class _FakeRouter:
    def __init__(self, route) -> None:
        self._route = route

    async def resolve(self, *, external_chat_id: int, chat_type):
        return self._route


class _BrokenRedis:
    async def exists(self, key):
        raise RuntimeError("redis unavailable")


def _mute_key() -> str:
    return f"mute:{EXT_CHAT}:{USER}"


def _neg_key() -> str:
    return f"mute-neg:{EXT_CHAT}:{USER}"


def _run_handler(a: ma.MaxAdapter, text: str = "привет") -> _FakeMessage:
    event = _event(text)
    asyncio.run(a._handle_message_created(event))
    return event.message


def test_precheck_positive_key_never_touches_db(monkeypatch):
    factory = _SessionFactory()
    redis = _FakeRedis()
    redis.store[_mute_key()] = "1"
    a = _adapter(redis=redis)
    a._router = _FakeRouter(ROUTE)
    monkeypatch.setattr(ma, "AsyncSessionLocal", factory)

    message = _run_handler(a)
    assert message.deleted
    assert factory.calls == 0


def test_precheck_db_fallback_mutes_and_warms_key(monkeypatch):
    until = datetime.now(tz=timezone.utc) + timedelta(hours=2)
    factory = _SessionFactory((_mute(level=2, mute_until=until),))
    redis = _FakeRedis()
    a = _adapter(redis=redis)
    a._router = _FakeRouter(ROUTE)
    monkeypatch.setattr(ma, "AsyncSessionLocal", factory)

    message = _run_handler(a)
    assert message.deleted
    assert factory.calls == 1
    assert redis.store[_mute_key()] == "1"
    assert 0 < redis.ttls[_mute_key()] <= 2 * 3600  # TTL до mute_until
    assert _neg_key() not in redis.store


def test_precheck_db_fallback_indefinite_mute_warms_without_ttl(monkeypatch):
    # Бессрочный мут: mute_until IS NULL, level > 0 (правило mute_semantics).
    factory = _SessionFactory((_mute(level=3, mute_until=None),))
    redis = _FakeRedis()
    a = _adapter(redis=redis)
    a._router = _FakeRouter(ROUTE)
    monkeypatch.setattr(ma, "AsyncSessionLocal", factory)

    message = _run_handler(a)
    assert message.deleted
    assert redis.store[_mute_key()] == "1"
    assert redis.ttls[_mute_key()] is None


def test_precheck_negative_cache_skips_db(monkeypatch):
    # Снятый мут (level=0, mute_until NULL) — не активен.
    factory = _SessionFactory((_mute(level=0, mute_until=None),))
    redis = _FakeRedis()
    a = _adapter(redis=redis)
    a._router = _FakeRouter(ROUTE)
    monkeypatch.setattr(ma, "AsyncSessionLocal", factory)

    assert not _run_handler(a).deleted
    assert factory.calls == 1
    assert redis.ttls[_neg_key()] == ma._MUTE_NEGATIVE_TTL == 60

    # Второе сообщение — negative-кэш, в БД не идём.
    assert not _run_handler(a).deleted
    assert factory.calls == 1


def test_precheck_redis_down_is_fail_open(monkeypatch):
    factory = _SessionFactory((_mute(level=4, mute_until=None),))
    a = _adapter(redis=_BrokenRedis())
    a._router = _FakeRouter(ROUTE)
    monkeypatch.setattr(ma, "AsyncSessionLocal", factory)

    assert not _run_handler(a).deleted
    assert factory.calls == 0
