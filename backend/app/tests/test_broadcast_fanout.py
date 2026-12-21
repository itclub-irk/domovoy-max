"""Тесты fan-out сегментной рассылки на несколько ботов.

Проверяем:
- агрегат статуса родителя по детям (`aggregate_status`);
- резолв сегмента по ботам: бот без чатов ребёнка не получает;
- `BroadcastService.create_fanout` — родитель + дети + доставки одной
  транзакцией, идемпотентность по idempotency_key;
- API-развилку `create_broadcast`: мульти-бот сегмент → fan-out, одиночный
  бот → прежний синхронный путь;
- каскадную отмену родителя на детей.

Без БД: фейковая сессия (как в test_p2_region.py / test_broadcast_reaper.py).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from app.db.models.broadcast import (  # noqa: E402
    Broadcast,
    BroadcastDelivery,
    BroadcastFormat,
    BroadcastKind,
    BroadcastStatus,
    DeliveryStatus,
)
from app.services import broadcast as broadcast_service_mod  # noqa: E402
from app.services.broadcast import BroadcastService  # noqa: E402
from app.services.broadcast_fanout import aggregate_status  # noqa: E402
from app.api.v1 import broadcasts as api  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, rows):
        if isinstance(rows, (list, tuple)):
            self._rows = list(rows)
        else:
            self._rows = [rows]

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        return self._rows[0]

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Txn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    """Сессия, отдающая заранее заданные результаты по порядку execute()."""

    def __init__(self, results: list | None = None):
        self._results = list(results or [])
        self.added: list = []

    async def execute(self, stmt):
        return _FakeResult(self._results.pop(0))

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    def begin(self):
        return _Txn()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _bc(
    *,
    bot_id=None,
    status=BroadcastStatus.queued,
    parent_id=None,
    targets=None,
    kind=BroadcastKind.multi_chat,
    tenant_id=None,
) -> Broadcast:
    return Broadcast(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        bot_id=bot_id or uuid.uuid4(),
        parent_id=parent_id,
        kind=kind,
        status=status,
        text="текст",
        format=BroadcastFormat.markdown,
        target_chat_ids=list(targets or []),
        created_at=datetime.now(tz=timezone.utc),
    )


def _run(coro):
    return asyncio.run(coro)


# ── aggregate_status ─────────────────────────────────────────────────────


def test_aggregate_all_queued():
    assert aggregate_status([BroadcastStatus.queued, BroadcastStatus.queued]) == (
        BroadcastStatus.queued
    )


def test_aggregate_any_sending():
    assert aggregate_status([BroadcastStatus.queued, BroadcastStatus.sending]) == (
        BroadcastStatus.sending
    )


def test_aggregate_all_sent():
    assert aggregate_status([BroadcastStatus.sent, BroadcastStatus.sent]) == (
        BroadcastStatus.sent
    )


def test_aggregate_sent_and_edited_is_edited():
    assert aggregate_status([BroadcastStatus.sent, BroadcastStatus.edited]) == (
        BroadcastStatus.edited
    )


def test_aggregate_partial_failure():
    assert aggregate_status([BroadcastStatus.sent, BroadcastStatus.failed]) == (
        BroadcastStatus.partially_failed
    )


def test_aggregate_all_failed_and_deleted():
    assert aggregate_status([BroadcastStatus.failed, BroadcastStatus.failed]) == (
        BroadcastStatus.failed
    )
    assert aggregate_status([BroadcastStatus.deleted, BroadcastStatus.deleted]) == (
        BroadcastStatus.deleted
    )


def test_aggregate_empty_is_draft():
    assert aggregate_status([]) == BroadcastStatus.draft


# ── Резолв сегмента по ботам ─────────────────────────────────────────────


class _Chat:
    def __init__(self, title="чат"):
        self.id = uuid.uuid4()
        self.title = title
        self.external_chat_id = 1
        self.geo_city = None
        self.geo_municipality = None
        self.geo_district = None
        self.geo_uk_name = None


def test_fanout_targets_skip_bot_without_chats(monkeypatch):
    bots = [SimpleNamespace(id=uuid.uuid4()), SimpleNamespace(id=uuid.uuid4())]
    chat_a = _Chat()

    async def fake_active_bots(session, *, tenant_id):
        return bots

    async def fake_resolve(session, *, tenant_id, bot, segment):
        return [chat_a] if bot.id == bots[0].id else []

    monkeypatch.setattr(api, "_active_bots", fake_active_bots)
    monkeypatch.setattr(api, "_resolve_segment_chat_rows", fake_resolve)

    targets = _run(api._resolve_fanout_targets(
        _FakeSession(), tenant_id=uuid.uuid4(), segment=api.SegmentFilter(geo_city="Примерск")
    ))
    assert list(targets) == [bots[0].id]
    assert targets[bots[0].id] == [chat_a.id]


# ── create_fanout ────────────────────────────────────────────────────────


def test_create_fanout_creates_parent_and_children(monkeypatch):
    bot_a, bot_b = uuid.uuid4(), uuid.uuid4()
    ca1, ca2, cb1 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    chats_rows = [(ca1, 101), (ca2, 102), (cb1, 201)]
    session = _FakeSession([chats_rows])
    monkeypatch.setattr(broadcast_service_mod, "AsyncSessionLocal", lambda: session)

    parent = _run(BroadcastService().create_fanout(
        tenant_id=uuid.uuid4(),
        author_external_id=0,
        kind=BroadcastKind.multi_chat,
        targets_by_bot={bot_a: [ca1, ca2], bot_b: [cb1]},
        text="Уважаемые жильцы",
    ))

    assert parent.parent_id is None
    assert parent.bot_id == bot_a
    assert set(parent.target_chat_ids) == {ca1, ca2, cb1}
    assert parent.status == BroadcastStatus.queued

    created_bc = [o for o in session.added if isinstance(o, Broadcast)]
    children = [o for o in created_bc if o.parent_id is not None]
    assert len(children) == 2
    assert {c.bot_id for c in children} == {bot_a, bot_b}
    assert all(c.parent_id == parent.id for c in children)
    by_bot = {c.bot_id: set(c.target_chat_ids) for c in children}
    assert by_bot[bot_a] == {ca1, ca2}
    assert by_bot[bot_b] == {cb1}

    deliveries = [o for o in session.added if isinstance(o, BroadcastDelivery)]
    assert len(deliveries) == 3
    child_ids = {c.id for c in children}
    assert all(d.broadcast_id in child_ids for d in deliveries)
    assert all(d.status == DeliveryStatus.pending for d in deliveries)


def test_create_fanout_idempotent(monkeypatch):
    existing = _bc()
    session = _FakeSession([existing])
    monkeypatch.setattr(broadcast_service_mod, "AsyncSessionLocal", lambda: session)

    parent = _run(BroadcastService().create_fanout(
        tenant_id=existing.tenant_id,
        author_external_id=0,
        kind=BroadcastKind.multi_chat,
        targets_by_bot={existing.bot_id: [uuid.uuid4()]},
        text="текст",
        idempotency_key=uuid.uuid4(),
    ))
    assert parent is existing
    assert session.added == []


# ── API: развилка fan-out / одиночный бот ────────────────────────────────


class _FakeService:
    def __init__(self):
        self.fanout: list[dict] = []
        self.regular: list[dict] = []

    async def create_fanout(self, **kwargs):
        self.fanout.append(kwargs)
        return kwargs["_parent"]

    async def create_and_queue(self, **kwargs):
        self.regular.append(kwargs)
        return kwargs["_bc"]


def _tenant():
    return SimpleNamespace(id=uuid.uuid4())


def _actor():
    return SimpleNamespace(user_id=uuid.uuid4())


def test_create_endpoint_fanout_two_bots(monkeypatch):
    tenant = _tenant()
    bot_a, bot_b = uuid.uuid4(), uuid.uuid4()
    ca, cb = uuid.uuid4(), uuid.uuid4()
    parent = _bc(bot_id=bot_a, targets=[ca, cb], tenant_id=tenant.id)

    async def fake_active_bots(session, *, tenant_id):
        return [SimpleNamespace(id=bot_a), SimpleNamespace(id=bot_b)]

    async def fake_fanout_targets(session, *, tenant_id, segment):
        return {bot_a: [ca], bot_b: [cb]}

    fake_service = _FakeService()

    async def fake_fanout(**kwargs):
        fake_service.fanout.append(kwargs)
        return parent

    fake_service.create_fanout = fake_fanout
    audited: list[dict] = []

    async def fake_audit(**kwargs):
        audited.append(kwargs)

    monkeypatch.setattr(api, "_active_bots", fake_active_bots)
    monkeypatch.setattr(api, "_resolve_fanout_targets", fake_fanout_targets)
    monkeypatch.setattr(api, "BroadcastService", lambda: fake_service)
    monkeypatch.setattr(api, "write_audit_autocommit", fake_audit)

    session = _FakeSession([[parent]])
    payload = api.BroadcastCreate(
        kind=BroadcastKind.multi_chat,
        text="рассылка по сегменту",
        segment=api.SegmentFilter(geo_city="Примерск"),
    )
    out = _run(api.create_broadcast(payload, _actor(), tenant, session))

    assert out.parent_id is None
    assert out.children_total == 2
    assert out.status == BroadcastStatus.queued
    assert len(fake_service.fanout) == 1
    assert fake_service.regular == []
    assert fake_service.fanout[0]["targets_by_bot"] == {bot_a: [ca], bot_b: [cb]}
    assert audited[0]["action"] == "broadcast.create"
    assert audited[0]["payload"]["fanout_bots"] == [str(bot_a), str(bot_b)]


def test_create_endpoint_single_bot_uses_regular_path(monkeypatch):
    tenant = _tenant()
    bot_id, chat_id = uuid.uuid4(), uuid.uuid4()
    bc = _bc(bot_id=bot_id, targets=[chat_id], tenant_id=tenant.id)

    async def fake_bot(session, *, tenant_id, payload):
        return SimpleNamespace(id=bot_id)

    async def fake_audit(**kwargs):
        return None

    created: list[dict] = []

    class _Svc:
        async def create_and_queue(self, **kwargs):
            created.append(kwargs)
            return bc

        async def create_fanout(self, **kwargs):  # pragma: no cover
            raise AssertionError("fan-out не должен вызываться")

    monkeypatch.setattr(api, "_resolve_sender_bot", fake_bot)
    monkeypatch.setattr(api, "BroadcastService", lambda: _Svc())
    monkeypatch.setattr(api, "write_audit_autocommit", fake_audit)

    # valid_ids → [chat_id], затем перечитывание рассылки → bc
    session = _FakeSession([[chat_id], [bc]])
    payload = api.BroadcastCreate(
        kind=BroadcastKind.multi_chat,
        text="один бот",
        target_chat_ids=[chat_id],
        bot_id=bot_id,
    )
    out = _run(api.create_broadcast(payload, _actor(), tenant, session))

    assert out.id == bc.id
    assert len(created) == 1
    assert created[0]["bot_id"] == bot_id


# ── Каскадная отмена ─────────────────────────────────────────────────────


def test_cancel_parent_cascades_to_children(monkeypatch):
    parent = _bc(status=BroadcastStatus.queued)
    child1 = _bc(status=BroadcastStatus.queued, parent_id=parent.id)
    child2 = _bc(status=BroadcastStatus.sent, parent_id=parent.id)
    session = _FakeSession([parent, [child1, child2]])
    monkeypatch.setattr(broadcast_service_mod, "AsyncSessionLocal", lambda: session)

    refreshed: list[uuid.UUID] = []

    async def fake_refresh(parent_id):
        refreshed.append(parent_id)

    monkeypatch.setattr(broadcast_service_mod, "refresh_parent_status", fake_refresh)

    assert _run(BroadcastService().cancel(parent.id)) is True
    assert parent.status == BroadcastStatus.cancelled
    assert child1.status == BroadcastStatus.cancelled
    assert child2.status == BroadcastStatus.sent  # уже ушла — не трогаем
    assert refreshed == [parent.id]


def test_cancel_non_queued_returns_false(monkeypatch):
    parent = _bc(status=BroadcastStatus.sending)
    session = _FakeSession([parent, []])
    monkeypatch.setattr(broadcast_service_mod, "AsyncSessionLocal", lambda: session)

    assert _run(BroadcastService().cancel(parent.id)) is False
