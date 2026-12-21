"""Тесты единого правила «активный мут» (`app/services/mute_semantics.py`).

Правило: активен = `mute_until > now` ИЛИ (`mute_until IS NULL` И `level > 0`).
Проверяем всех потребителей: `GET /moderation/mutes`, unblock-бот (`_active_mutes`),
дашборд (`_count_active_mutes`) и оба release-пути (UI-кнопка и approve заявки).

БД — SQLite in-memory: таблица `mute_state` создаётся из настоящей модели,
запросы идут реальным SQL через async-фасад над sync Session.
Мутации release/apply проверяются на замоканной AsyncSession (как в test_mutes_manual.py).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.api.v1 import dashboard as dashboard_api  # noqa: E402
from app.api.v1 import moderation as mod_api  # noqa: E402
from app.db.models.moderation import MuteState  # noqa: E402
from app.services import unblock_service  # noqa: E402
from app.services.moderation_db import apply_manual_mute  # noqa: E402
from app.services.unblock_service import release_mute_core  # noqa: E402

NOW = datetime.now(tz=timezone.utc)
TENANT = uuid.uuid4()
CHAT = uuid.uuid4()

# external_user_id → (level, mute_until, смысл)
STATES = {
    101: (0, None, "никогда не мутился"),
    102: (1, None, "ручной бессрочный"),
    103: (0, None, "снятый (release)"),
    104: (2, NOW + timedelta(days=1), "временный активный"),
    105: (2, NOW - timedelta(days=1), "истёк"),
    106: (4, None, "бессрочный (авто/бан)"),
}
ACTIVE_IDS = [102, 104, 106]


class _AsyncOverSync:
    """AsyncSession-фасад над sync Session для чтения real-SQL в тестах."""

    def __init__(self, session: Session):
        self._s = session

    async def execute(self, stmt, *args, **kwargs):
        return self._s.execute(stmt, *args, **kwargs)


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite://")
    MuteState.__table__.create(engine)
    with Session(engine) as s:
        s.add_all(
            MuteState(
                tenant_id=TENANT,
                chat_id=CHAT,
                external_user_id=user_id,
                level=level,
                mute_until=mute_until,
            )
            for user_id, (level, mute_until, _) in STATES.items()
        )
        s.commit()
        yield _AsyncOverSync(s)


def _external_ids(rows) -> list[int]:
    return sorted(m.external_user_id for m in rows)


# ── API /moderation/mutes?active_only=true ───────────────────────────────

def test_api_active_only_shows_indefinite_manual_mute(db_session) -> None:
    tenant = MagicMock(id=TENANT)
    rows = asyncio.run(mod_api.list_mutes(None, tenant, db_session, active_only=True))
    assert _external_ids(rows) == ACTIVE_IDS


def test_api_all_shows_released_and_expired(db_session) -> None:
    tenant = MagicMock(id=TENANT)
    rows = asyncio.run(mod_api.list_mutes(None, tenant, db_session, active_only=False))
    assert _external_ids(rows) == sorted(STATES)


# ── Unblock-бот ──────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("user_id", "expected"),
    [
        (102, True),   # ручной бессрочный (level=1, until NULL) — баг «нет блокировок»
        (103, False),  # снят
        (104, True),
        (105, False),
        (101, False),  # warn без мута
    ],
)
def test_unblock_active_mutes(db_session, user_id: int, expected: bool) -> None:
    mutes = asyncio.run(
        unblock_service._active_mutes(
            db_session, tenant_id=TENANT, external_user_id=user_id, now=NOW
        )
    )
    assert bool(mutes) is expected


def test_unblock_released_mute_gone_after_release(db_session, monkeypatch) -> None:
    async def _no_audit(*args, **kwargs):
        return None

    monkeypatch.setattr("app.services.audit_service.write_audit", _no_audit)
    mutes = asyncio.run(
        unblock_service._active_mutes(
            db_session, tenant_id=TENANT, external_user_id=102, now=NOW
        )
    )
    assert len(mutes) == 1
    asyncio.run(
        release_mute_core(
            db_session, mute=mutes[0], actor_user_id=None, reason=None,
            action_label="mute.release",
        )
    )
    assert mutes[0].level == 0
    left = asyncio.run(
        unblock_service._active_mutes(
            db_session, tenant_id=TENANT, external_user_id=102, now=NOW
        )
    )
    assert left == []


# ── Дашборд ──────────────────────────────────────────────────────────────

def test_dashboard_counts_indefinite_mutes(db_session) -> None:
    count = asyncio.run(dashboard_api._count_active_mutes(db_session, TENANT, NOW))
    assert count == len(ACTIVE_IDS)


# ── Release: единая точка ────────────────────────────────────────────────

def _mock_session() -> AsyncMock:
    return AsyncMock()


def test_release_core_resets_level_and_until() -> None:
    async def _run():
        mute = MuteState(
            tenant_id=TENANT, chat_id=CHAT, external_user_id=104,
            level=4, mute_until=datetime.now(tz=timezone.utc) + timedelta(hours=2),
            lifetime_count=3, month_count=1, week_count=1,
        )
        was_until = await release_mute_core(
            _mock_session(), mute=mute, actor_user_id=None, reason="test",
            action_label="mute.release",
        )
        assert mute.mute_until is None
        assert mute.level == 0
        assert was_until is not None

    asyncio.run(_run())


def test_release_core_drops_indefinite_marker() -> None:
    async def _run():
        mute = MuteState(
            tenant_id=TENANT, chat_id=CHAT, external_user_id=102,
            level=1, mute_until=None, lifetime_count=0, month_count=0, week_count=0,
        )
        await release_mute_core(
            _mock_session(), mute=mute, actor_user_id=None, reason=None,
            action_label="mute.release",
        )
        assert mute.level == 0
        assert mute.mute_until is None

    asyncio.run(_run())


class _FakeRedis:
    deleted: list[str] = []

    @classmethod
    def from_url(cls, url, decode_responses=True):
        return cls()

    async def delete(self, key):
        type(self).deleted.append(key)

    async def aclose(self):
        pass


class _QueueSession:
    def __init__(self, *results):
        self._results = list(results)
        self.added: list = []
        self.committed = False

    async def execute(self, stmt):
        return self._results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True


def _result(value):
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


def test_api_release_goes_through_release_core(monkeypatch) -> None:
    tenant = MagicMock(id=TENANT)
    actor = MagicMock(user_id=uuid.uuid4())
    chat = MagicMock(external_chat_id=555)
    mute = MuteState(
        tenant_id=TENANT, chat_id=CHAT, external_user_id=104,
        level=4, mute_until=datetime.now(tz=timezone.utc) + timedelta(hours=1),
        lifetime_count=0, month_count=0, week_count=0,
    )
    session = _QueueSession(_result(chat), _result(mute))
    _FakeRedis.deleted = []
    monkeypatch.setattr(mod_api, "Redis", _FakeRedis)

    payload = mod_api.MuteRelease(chat_id=CHAT, external_user_id=104, reason="снят")
    asyncio.run(mod_api.release_mute(payload, actor, tenant, session))

    assert mute.mute_until is None
    assert mute.level == 0
    assert session.committed
    assert _FakeRedis.deleted == ["mute:555:104"]
    audit = session.added[0]
    assert audit.action == "mute.release"
    assert audit.payload["level"] == 4  # прежний уровень в аудит
    assert audit.payload["external_chat_id"] == 555


# ── Ручной бессрочный мут помечается level >= 1 ──────────────────────────

def test_manual_indefinite_mute_sets_level_marker() -> None:
    async def _run():
        session = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = MuteState(
            tenant_id=TENANT, chat_id=CHAT, external_user_id=102,
            level=0, mute_until=None, lifetime_count=0, month_count=0, week_count=0,
        )
        session.execute.return_value = result

        mute = await apply_manual_mute(
            session, tenant_id=TENANT, chat_id=CHAT, external_user_id=102,
            duration_minutes=None, reason="спам", actor_user_id=None,
        )
        assert mute.mute_until is None
        assert mute.level >= 1

    asyncio.run(_run())


def test_manual_indefinite_mute_keeps_higher_level() -> None:
    async def _run():
        session = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = MuteState(
            tenant_id=TENANT, chat_id=CHAT, external_user_id=106,
            level=4, mute_until=None, lifetime_count=2, month_count=1, week_count=1,
        )
        session.execute.return_value = result

        mute = await apply_manual_mute(
            session, tenant_id=TENANT, chat_id=CHAT, external_user_id=106,
            duration_minutes=None, reason=None, actor_user_id=None,
        )
        assert mute.level == 4

    asyncio.run(_run())
