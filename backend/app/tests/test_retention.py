"""Тесты ретенции персональных/диагностических данных (`services/retention.py`).

Проверяем:
- `violation.message_text` обнуляется только у старых строк с непустым текстом
  (`message_text IS NOT NULL` + cutoff), пачками по `LIMIT n`;
- `ai_log` / `emergency_trigger_log` / `audit_log` удаляются пачками, цикл
  останавливается на пустой пачке;
- счётчики суммируются по пачкам, общий проход пишет один audit
  `retention.purge`;
- audit пишется после очистки audit-лога (порядок вызовов).

БД — фейковая сессия с очередью `rowcount` (как в test_broadcast_reaper.py).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy.dialects import postgresql  # noqa: E402

from app.services import retention  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeResult:
    def __init__(self, rowcount: int):
        self.rowcount = rowcount


class _FakeTxn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    """Сессия-фейк: `rowcounts` — очередь ответов на execute()."""

    def __init__(self, rowcounts: list[int]):
        self.rowcounts = list(rowcounts)
        self.stmts: list = []
        self.begins = 0

    async def execute(self, stmt):
        self.stmts.append(stmt)
        if not self.rowcounts:
            return _FakeResult(0)
        return _FakeResult(self.rowcounts.pop(0))

    def begin(self):
        self.begins += 1
        return _FakeTxn()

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


def _sqls(session: _FakeSession) -> list[str]:
    return [_sql(stmt) for stmt in session.stmts]


# ── violation.message_text ───────────────────────────────────────────────


def test_violation_text_purge_updates_old_non_empty_rows_in_batches():
    session = _FakeSession([3, 0])

    total = _run(
        retention.purge_violation_texts(
            older_than_days=90,
            batch_size=500,
            now=NOW,
            session_factory=lambda: session,
        )
    )

    assert total == 3
    assert session.begins == 2  # по транзакции на пачку, включая пустую
    sqls = _sqls(session)
    assert all("UPDATE violation SET message_text=NULL" in s for s in sqls)
    assert all("violation.message_text IS NOT NULL" in s for s in sqls)
    assert all("LIMIT 500" in s for s in sqls)
    cutoff = (NOW - timedelta(days=90)).isoformat(sep=" ")
    assert all(cutoff in s for s in sqls)


def test_violation_text_purge_respects_configured_window(monkeypatch):
    monkeypatch.setattr(retention.settings, "retention_violation_text_days", 30)
    session = _FakeSession([0])

    _run(retention.purge_violation_texts(now=NOW, session_factory=lambda: session))

    assert (NOW - timedelta(days=30)).isoformat(sep=" ") in _sqls(session)[0]


# ── Удаление строк ───────────────────────────────────────────────────────


def test_purge_ai_log_deletes_old_rows_until_empty():
    session = _FakeSession([10, 4, 0])

    total = _run(
        retention.purge_ai_log(
            older_than_days=90, batch_size=100, now=NOW, session_factory=lambda: session
        )
    )

    assert total == 14
    sqls = _sqls(session)
    assert len(sqls) == 3
    assert all("DELETE FROM ai_log WHERE" in s for s in sqls)
    assert all("ai_log.ts <" in s for s in sqls)
    assert all("LIMIT 100" in s for s in sqls)


def test_purge_audit_log_uses_audit_table():
    session = _FakeSession([5, 0])

    total = _run(
        retention.purge_audit_log(now=NOW, session_factory=lambda: session)
    )

    assert total == 5
    sqls = _sqls(session)
    assert all("DELETE FROM audit_log WHERE" in s for s in sqls)
    cutoff = (NOW - timedelta(days=retention.settings.retention_audit_log_days)).isoformat(
        sep=" "
    )
    assert all(cutoff in s for s in sqls)


def test_purge_trigger_log_uses_its_own_retention_window():
    session = _FakeSession([2, 0])

    total = _run(
        retention.purge_trigger_log(now=NOW, session_factory=lambda: session)
    )

    assert total == 2
    sqls = _sqls(session)
    assert all("DELETE FROM emergency_trigger_log WHERE" in s for s in sqls)
    cutoff = (NOW - timedelta(days=retention.settings.retention_trigger_log_days)).isoformat(
        sep=" "
    )
    assert all(cutoff in s for s in sqls)


# ── Общий проход + audit ─────────────────────────────────────────────────


def test_run_retention_purge_returns_counters_and_writes_single_audit(monkeypatch):
    # violation: 3+0, ai_log: 10+0, trigger: 2+0, audit: 7+0
    session = _FakeSession([3, 0, 10, 0, 2, 0, 7, 0])
    audits: list[dict] = []

    async def _audit(**kwargs):
        audits.append(kwargs)

    monkeypatch.setattr(retention, "write_audit_autocommit", _audit)

    counters = _run(
        retention.run_retention_purge(now=NOW, session_factory=lambda: session)
    )

    assert counters == {
        "violation_texts_cleared": 3,
        "ai_log_deleted": 10,
        "trigger_log_deleted": 2,
        "audit_log_deleted": 7,
    }
    assert len(audits) == 1
    audit = audits[0]
    assert audit["action"] == "retention.purge"
    assert audit["tenant_id"] is None
    assert audit["actor_user_id"] is None
    assert audit["payload"] == counters


def test_run_retention_purge_audits_after_audit_log_cleanup(monkeypatch):
    order: list[str] = []
    session = _FakeSession([0, 0, 0, 0])

    original_execute = session.execute

    async def _execute(stmt):
        order.append(_sql(stmt))
        return await original_execute(stmt)

    session.execute = _execute  # type: ignore[method-assign]

    async def _audit(**kwargs):
        order.append("AUDIT")

    monkeypatch.setattr(retention, "write_audit_autocommit", _audit)

    _run(retention.run_retention_purge(now=NOW, session_factory=lambda: session))

    assert order[-1] == "AUDIT"
    assert any("audit_log" in item for item in order[:-1])
