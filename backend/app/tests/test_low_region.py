"""Тесты region / joinspam / broadcasts.

Без реальной БД: AsyncSessionLocal патчится фейковой сессией, Redis —
in-memory stub. Асинхронные кейсы — через asyncio.run (pytest-asyncio в
проекте нет), sqlalchemy/asyncpg пропускаем через importorskip.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.api.v1 import broadcasts as broadcasts_api  # noqa: E402
from app.api.v1 import region as region_api  # noqa: E402
from app.db.models.broadcast import BroadcastKind  # noqa: E402
from app.db.models.core import Chat  # noqa: E402
from app.db.models.region import JoinSpamIncident, UkRepresentative  # noqa: E402
from app.services import joinspam  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _Scalars:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class _Result:
    """Результат одного execute: rows — список объектов этого запроса."""

    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return _Scalars(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Session:
    """Минимальный AsyncSession: execute отдаёт результаты по очереди,
    add/delete/commit — заглушки; commit_error — одноразовый сбой commit."""

    def __init__(self, results: list, commit_error: Exception | None = None):
        self._results = list(results)
        self.added: list = []
        self.deleted: list = []
        self.commits = 0
        self.rollbacks = 0
        self.commit_error = commit_error

    async def execute(self, stmt):
        rows = self._results.pop(0) if self._results else []
        return _Result(rows)

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.commits += 1
        if self.commit_error is not None:
            error, self.commit_error = self.commit_error, None
            raise error

    async def rollback(self):
        self.rollbacks += 1

    async def flush(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _SessionFactory:
    """Очередь фейковых сессий: каждый `async with AsyncSessionLocal()`
    получает свою. Элемент очереди — список результатов execute."""

    def __init__(self, queue: list):
        self._queue = list(queue)
        self.sessions: list[_Session] = []

    def __call__(self):
        entry = self._queue.pop(0) if self._queue else []
        session = _Session(entry)
        self.sessions.append(session)
        return session


class _FakeRedis:
    """In-memory stub Redis: sorted-set окна + kv для кэша списков."""

    def __init__(self):
        self.store: dict[str, dict[str, int]] = {}
        self.kv: dict[str, str] = {}

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, value, ex=None):
        self.kv[key] = value
        return True

    async def delete(self, key):
        self.kv.pop(key, None)
        return 1

    async def incr(self, key):
        self.kv[key] = str(int(self.kv.get(key, 0)) + 1)
        return int(self.kv[key])

    async def zadd(self, key, mapping):
        self.store.setdefault(key, {}).update(mapping)

    async def zremrangebyscore(self, key, min_s, max_s):
        self.store[key] = {
            m: s for m, s in self.store.get(key, {}).items()
            if not (min_s <= s <= max_s)
        }

    async def expire(self, key, ttl):
        pass

    async def zcard(self, key):
        return len(self.store.get(key, {}))

    async def zrange(self, key, start, stop):
        return sorted(self.store.get(key, {}).keys(),
                      key=lambda c: self.store[key][c])


class _FakeBot:
    """MAX-клиент: get_chat_member возвращает участника или падает."""

    def __init__(self, member=None, error: Exception | None = None):
        self._member = member
        self._error = error
        self.calls: list[tuple[int, int]] = []

    async def get_chat_member(self, chat_id, user_id):
        self.calls.append((chat_id, user_id))
        if self._error is not None:
            raise self._error
        return self._member


def _actor():
    return SimpleNamespace(user_id=uuid.uuid4())


def _tenant():
    return SimpleNamespace(id=uuid.uuid4(), settings={})


def _chat(title: str, bot_id=None, external_chat_id: int = -1001) -> Chat:
    return Chat(
        tenant_id=uuid.uuid4(),
        bot_id=bot_id or uuid.uuid4(),
        external_chat_id=external_chat_id,
        chat_type="chat",
        title=title,
    )


# ── Импорт представителей УК ─────────────────────────────────────────────


def test_ukrep_import_skips_duplicate_rows():
    """Повтор (uk_name, user_id) в CSV пропускается, а не роняет импорт."""
    session = _Session([[]])
    payload = region_api.UkRepImportIn(csv_text="uk_name,user_id\nУК1,42\nУК1,42\n")

    out = asyncio.run(region_api.import_uk_representatives(
        payload, _actor(), _tenant(), session, None
    ))

    assert out.created == 1
    assert out.skipped_duplicates == 1
    assert out.errors == []
    created = [o for o in session.added if isinstance(o, UkRepresentative)]
    assert len(created) == 1
    assert session.commits == 1


def test_ukrep_update_unique_conflict_returns_409():
    """IntegrityError на commit (уникальность в УК) → 409, а не 500."""
    tenant = _tenant()
    row = UkRepresentative(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        uk_name="УК1",
        external_user_id=42,
        is_active=True,
        make_admin=True,
    )
    session = _Session([[row]])
    session.commit_error = IntegrityError(
        "UPDATE uk_representative", {}, Exception("uq_ukrep_tenant_uk_user")
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(region_api.update_uk_representative(
            row.id, region_api.UkRepUpdate(note="x"), _actor(), tenant, session, None
        ))

    assert exc.value.status_code == 409
    assert session.rollbacks == 1


# ── Импорт реестра и рассылки ────────────────────────────────────────────


def test_import_registry_ambiguous_title_reports_error():
    """Дубли title у разных чатов — ошибка строки, а не молчаливая замена."""
    first = _chat("Дом 1", external_chat_id=-1001)
    second = _chat("Дом 1", external_chat_id=-1002)
    session = _Session([[first, second], []])
    payload = region_api.RegistryImportIn(csv_text="title\nДом 1\n")

    out = asyncio.run(region_api.import_registry(
        payload, _actor(), _tenant(), session
    ))

    assert out.matched == 0
    assert out.unmatched == []
    assert len(out.errors) == 1
    assert "неоднозначен" in out.errors[0]


def test_create_broadcast_rejects_empty_segment():
    """Сегмент без единого фильтра = весь тенант: 400 до любых запросов."""
    payload = broadcasts_api.BroadcastCreate(
        kind=BroadcastKind.multi_chat,
        text="привет",
        segment=broadcasts_api.SegmentFilter(),
    )

    with pytest.raises(HTTPException) as exc:
        asyncio.run(broadcasts_api.create_broadcast(
            payload, _actor(), _tenant(), None
        ))

    assert exc.value.status_code == 400
    assert "Пустой сегмент" in exc.value.detail


def test_chat_geo_update_max_lengths():
    """Geo-поля ограничены длиной колонок БД: 128/128/128/255/255."""
    region_api.ChatGeoUpdate(geo_city="x" * 128)
    region_api.ChatGeoUpdate(geo_address="x" * 255)
    region_api.ChatGeoUpdate(geo_uk_name="x" * 255)

    with pytest.raises(ValidationError):
        region_api.ChatGeoUpdate(geo_city="x" * 129)
    with pytest.raises(ValidationError):
        region_api.ChatGeoUpdate(geo_address="x" * 256)


# ── Join-spam: имя приглашающего ─────────────────────────────────────────


def _run_two_adds(bot, factory, tenant_id):
    """Два добавления одним приглашающим: первый — ниже порога, второй —
    инцидент (threshold=2)."""
    settings = {"joinspam_chats_threshold": 2, "joinspam_window_minutes": 10}
    redis = _FakeRedis()

    first = asyncio.run(joinspam.handle_user_added(
        redis, tenant_id=tenant_id, tenant_settings=settings,
        external_chat_id=-1001, chat_title="Чат 1",
        user_id=42, user_name="Скамер", inviter_id=99, max_bot=bot,
    ))
    second = asyncio.run(joinspam.handle_user_added(
        redis, tenant_id=tenant_id, tenant_settings=settings,
        external_chat_id=-1002, chat_title="Чат 2",
        user_id=43, user_name="Скамер", inviter_id=99, max_bot=bot,
    ))
    return first, second


def test_inviter_name_resolved_from_max(monkeypatch):
    """Имя приглашающего подтягивается из MAX при сложившемся инциденте."""
    member = SimpleNamespace(first_name="Иван", last_name="Петров", username=None)
    bot = _FakeBot(member=member)
    factory = _SessionFactory([[[], []], [[]]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    settings = {"joinspam_chats_threshold": 2, "joinspam_window_minutes": 10}
    redis = _FakeRedis()
    tenant_id = uuid.uuid4()

    first = asyncio.run(joinspam.handle_user_added(
        redis, tenant_id=tenant_id, tenant_settings=settings,
        external_chat_id=-1001, chat_title="Чат 1",
        user_id=42, user_name="Скамер", inviter_id=99, max_bot=bot,
    ))

    assert first["inviter"]["outcome"] == "below_threshold"
    # На первом вызове инцидент не сложился — MAX не дёргаем.
    assert bot.calls == []

    second = asyncio.run(joinspam.handle_user_added(
        redis, tenant_id=tenant_id, tenant_settings=settings,
        external_chat_id=-1002, chat_title="Чат 2",
        user_id=43, user_name="Скамер", inviter_id=99, max_bot=bot,
    ))

    assert second["inviter"]["outcome"] == "incident_created"
    assert bot.calls == [(-1002, 99)]
    incident = next(o for o in factory.sessions[-1].added
                    if isinstance(o, JoinSpamIncident))
    assert incident.user_name == "Иван Петров"


def test_inviter_name_lookup_failure_is_tolerated(monkeypatch):
    """Сбой get_chat_member не роняет обработку: имя остаётся пустым."""
    bot = _FakeBot(error=RuntimeError("boom"))
    factory = _SessionFactory([[[], []], [[]]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    with capture_logs() as logs:
        _, second = _run_two_adds(bot, factory, uuid.uuid4())

    assert second["inviter"]["outcome"] == "incident_created"
    incident = next(o for o in factory.sessions[-1].added
                    if isinstance(o, JoinSpamIncident))
    assert incident.user_name is None
    failed = [e for e in logs if e["event"] == "joinspam.member_name_failed"]
    assert failed
    assert failed[-1]["subject_id"] == 99


# ── Join-spam: title чатов инцидента ─────────────────────────────────────


def test_list_incidents_fills_chat_titles():
    """Title чатов снимка подтягиваются из таблицы chats по external_chat_id."""
    tenant = _tenant()
    incident = JoinSpamIncident(
        id=uuid.uuid4(),
        tenant_id=tenant.id,
        external_user_id=5,
        user_name="X",
        subject_kind="inviter",
        inviter_id=None,
        chat_ids=[{"external_chat_id": -1001, "title": None}],
        chats_count=1,
        window_minutes=10,
        status="open",
        action_taken=None,
        resolved_at=None,
        created_at=datetime.now(timezone.utc),
    )
    session = _Session([[incident], [(-1001, "Дом на Ленина")]])

    out = asyncio.run(region_api.list_incidents(None, tenant, session, None))

    assert out[0].chat_ids[0]["title"] == "Дом на Ленина"
    # ORM-запись не мутируется: title живёт только в ответе.
    assert incident.chat_ids[0]["title"] is None
