"""Тесты startup-reaper'а рассылок (`services/broadcast_reaper.py`).

Главное:
- в `failed` уходят только `sending` старше cutoff (проверяем SQL-предикат:
  `status='sending' AND updated_at < cutoff`);
- на каждую затронутую рассылку пишется audit `broadcast.reap` в той же
  транзакции;
- пустая выборка — без audit и без ошибок;
- `queued` не трогаем, только считаем (индикатор мёртвого планировщика).

БД — фейковая сессия (как в test_p2_region.py).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy.dialects import postgresql  # noqa: E402

from app.services import broadcast_reaper as reaper  # noqa: E402


# ── Фейковая сессия ──────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, rows: list):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)

    def scalar_one(self):
        return self._rows[0] if self._rows else 0


class _FakeTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, rows: list):
        self._rows = rows
        self.stmt = None
        self.added: list = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, stmt):
        self.stmt = stmt
        return _FakeResult(self._rows)

    def add(self, obj):
        self.added.append(obj)

    def begin(self):
        return _FakeTxn()

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _sql(stmt) -> str:
    return str(
        stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _run(coro):
    return asyncio.run(coro)


NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


# ── reap_stale_sending ───────────────────────────────────────────────────


def test_reaper_marks_only_stale_sending_failed():
    bid, tid = uuid.uuid4(), uuid.uuid4()
    session = _FakeSession([(bid, tid)])

    ids = _run(
        reaper.reap_stale_sending(
            older_than_minutes=30, now=NOW, session_factory=lambda: session
        )
    )

    assert ids == [bid]
    sql = _sql(session.stmt)
    assert "UPDATE broadcast SET status='failed'" in sql
    assert "broadcast.status = 'sending'" in sql
    cutoff = (NOW - timedelta(minutes=30)).isoformat(sep=" ")
    assert cutoff in sql  # только записи старше cutoff
    assert "RETURNING" in sql


def test_reaper_writes_audit_per_broadcast():
    rows = [(uuid.uuid4(), uuid.uuid4()), (uuid.uuid4(), uuid.uuid4())]
    session = _FakeSession(rows)

    _run(
        reaper.reap_stale_sending(
            older_than_minutes=45, now=NOW, session_factory=lambda: session
        )
    )

    assert len(session.added) == 2
    for audit, (bid, tid) in zip(session.added, rows):
        assert audit.action == "broadcast.reap"
        assert audit.actor_user_id is None
        assert audit.tenant_id == tid
        assert audit.target_type == "broadcast"
        assert audit.target_id == str(bid)
        assert audit.payload["reason"] == "stale_sending"
        assert audit.payload["previous_status"] == "sending"
        assert audit.payload["new_status"] == "failed"
        assert audit.payload["older_than_minutes"] == 45


def test_reaper_noop_when_nothing_stale():
    session = _FakeSession([])

    ids = _run(
        reaper.reap_stale_sending(now=NOW, session_factory=lambda: session)
    )

    assert ids == []
    assert session.added == []
    assert "broadcast.status = 'sending'" in _sql(session.stmt)


def test_reaper_respects_configured_window(monkeypatch):
    session = _FakeSession([])
    monkeypatch.setattr(reaper.settings, "broadcast_reap_stale_sending_minutes", 90)

    _run(reaper.reap_stale_sending(now=NOW, session_factory=lambda: session))

    cutoff = (NOW - timedelta(minutes=90)).isoformat(sep=" ")
    assert cutoff in _sql(session.stmt)


# ── count_stale_queued ───────────────────────────────────────────────────


def test_count_stale_queued_reads_queued_only():
    session = _FakeSession([7])

    total = _run(
        reaper.count_stale_queued(now=NOW, session_factory=lambda: session)
    )

    assert total == 7
    sql = _sql(session.stmt)
    assert "broadcast.status = 'queued'" in sql
    assert (NOW - timedelta(days=1)).isoformat(sep=" ") in sql
