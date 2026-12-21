"""Тесты фоновых job'ов правки/отзыва рассылок.

Проверяем:
- `start_job`: валидация (404/409-кейсы), план цели (родитель + дети),
  идемпотентность повторного запуска, пока job ещё идёт;
- `_run_job`: прогресс в Redis (промежуточные сохранения), финальные
  счётчики, audit `broadcast.edit` / `broadcast.revoke`, refresh родителя.

Без БД/Redis: фейковая сессия и in-memory Redis (как в test_p2_region.py).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from app.db.models.broadcast import (  # noqa: E402
    Broadcast,
    BroadcastFormat,
    BroadcastKind,
    BroadcastStatus,
)
from app.services import broadcast_jobs as jobs  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def aclose(self):
        pass


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows) if isinstance(rows, (list, tuple)) else [rows]

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _Txn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, results: list):
        self._results = list(results)

    async def execute(self, stmt):
        return _FakeResult(self._results.pop(0))

    def begin(self):
        return _Txn()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeClient:
    async def close_session(self):
        pass


def _bc(*, status=BroadcastStatus.sent, parent_id=None, bot_id=None, text="старый") -> Broadcast:
    return Broadcast(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        bot_id=bot_id or uuid.uuid4(),
        parent_id=parent_id,
        kind=BroadcastKind.multi_chat,
        status=status,
        text=text,
        format=BroadcastFormat.markdown,
        target_chat_ids=[],
        created_at=datetime.now(tz=timezone.utc),
    )


def _meta(root, children, counts: dict) -> dict:
    return {
        "job_id": str(uuid.uuid4()),
        "action": "edit",
        "broadcast_id": str(root.id),
        "status": "running",
        "broadcasts_total": 1 + len(children),
        "deliveries_total": sum(counts.values()),
        "targets_by_broadcast": {str(k): v for k, v in counts.items()},
        "processed": 0,
        "edited": 0,
        "deleted": 0,
        "failed": 0,
        "errors": [],
        "text_preview": "новый",
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
    }


# ── start_job ────────────────────────────────────────────────────────────


def test_start_job_not_found(monkeypatch):
    monkeypatch.setattr(jobs, "AsyncSessionLocal", lambda: _FakeSession([[]]))
    with pytest.raises(LookupError):
        asyncio.run(jobs.start_job(
            tenant_id=uuid.uuid4(), actor_user_id=uuid.uuid4(),
            broadcast_id=uuid.uuid4(), action="edit", new_text="новый",
        ))


def test_start_job_rejects_edit_of_deleted(monkeypatch):
    root = _bc(status=BroadcastStatus.deleted)
    monkeypatch.setattr(jobs, "AsyncSessionLocal", lambda: _FakeSession([root, []]))
    with pytest.raises(ValueError, match="cannot edit"):
        asyncio.run(jobs.start_job(
            tenant_id=root.tenant_id, actor_user_id=uuid.uuid4(),
            broadcast_id=root.id, action="edit", new_text="новый",
        ))


def test_start_job_plan_includes_children(monkeypatch):
    """Fan-out родитель: в job попадают и дети, deliveries_total — сумма."""
    root = _bc(status=BroadcastStatus.sent)
    child1 = _bc(parent_id=root.id)
    child2 = _bc(parent_id=root.id)
    counts_rows = [(root.id, 2), (child1.id, 3), (child2.id, 4)]
    monkeypatch.setattr(
        jobs, "AsyncSessionLocal", lambda: _FakeSession([root, [child1, child2], counts_rows])
    )
    redis = _FakeRedis()
    monkeypatch.setattr(jobs, "_new_redis", lambda: _make(redis))
    started: list[dict] = []

    async def fake_run(**kwargs):
        started.append(kwargs)

    monkeypatch.setattr(jobs, "_run_job", fake_run)

    async def main():
        meta = await jobs.start_job(
            tenant_id=root.tenant_id, actor_user_id=uuid.uuid4(),
            broadcast_id=root.id, action="edit", new_text="новый",
        )
        await asyncio.sleep(0)
        return meta

    meta = asyncio.run(main())
    assert meta["broadcasts_total"] == 3
    assert meta["deliveries_total"] == 9
    assert meta["targets_by_broadcast"][str(child2.id)] == 4
    assert started[0]["broadcast_ids"] == [root.id, child1.id, child2.id]
    assert redis.store  # job записан


def _make(redis):
    async def _get():
        return redis
    return _get()


def test_start_job_reuses_running_job(monkeypatch):
    """Пока job по рассылке идёт, второй запуск возвращает тот же job."""
    root = _bc(status=BroadcastStatus.sent)
    monkeypatch.setattr(
        jobs, "AsyncSessionLocal",
        lambda: _FakeSession([root, [], [(root.id, 5)]]),
    )
    redis = _FakeRedis()
    monkeypatch.setattr(jobs, "_new_redis", lambda: _make(redis))
    started: list[dict] = []

    async def main():
        gate = asyncio.Event()

        async def fake_run(**kwargs):
            started.append(kwargs)
            await gate.wait()

        monkeypatch.setattr(jobs, "_run_job", fake_run)
        meta1 = await jobs.start_job(
            tenant_id=root.tenant_id, actor_user_id=uuid.uuid4(),
            broadcast_id=root.id, action="edit", new_text="новый",
        )
        meta2 = await jobs.start_job(
            tenant_id=root.tenant_id, actor_user_id=uuid.uuid4(),
            broadcast_id=root.id, action="edit", new_text="другой",
        )
        gate.set()
        await asyncio.sleep(0)
        return meta1, meta2

    meta1, meta2 = asyncio.run(main())
    assert meta2["job_id"] == meta1["job_id"]
    assert meta2.get("reused") is True
    assert len(started) == 1


# ── _run_job ─────────────────────────────────────────────────────────────


def _setup_runner(monkeypatch, *, action, rows, deliveries: dict, failures=None):
    failures = failures or set()
    redis = _FakeRedis()
    monkeypatch.setattr(jobs, "_new_redis", lambda: _make(redis))
    snapshots: list[dict] = []
    real_save = jobs._save_job

    async def spy_save(r, tenant_id, job_id, meta):
        snapshots.append(dict(meta))
        await real_save(r, tenant_id, job_id, meta)

    monkeypatch.setattr(jobs, "_save_job", spy_save)

    bots = [
        SimpleNamespace(id=bc.bot_id, token_encrypted="enc") for bc in rows
    ]
    monkeypatch.setattr(
        jobs, "AsyncSessionLocal", lambda: _FakeSession([rows, bots])
    )
    monkeypatch.setattr(jobs, "decrypt", lambda token: "plain-token")
    monkeypatch.setattr(jobs, "make_max_bot", lambda token: _FakeClient())

    class FakeEditor:
        def __init__(self, *, bot, rps):
            self.bot = bot

        async def _emit(self, broadcast_id, on_delivery, ok_value):
            n = deliveries[broadcast_id]
            for i in range(n):
                ok = i not in failures
                await on_delivery(ok, None if ok else "MAX API 500", 1000 + i)
            return SimpleNamespace(targets_total=n, delivered=n, failed=sum(
                1 for i in range(n) if i in failures
            ))

        async def edit_text(self, broadcast_id, text, *, on_delivery=None):
            return await self._emit(broadcast_id, on_delivery, text)

        async def delete_all(self, broadcast_id, *, on_delivery=None):
            return await self._emit(broadcast_id, on_delivery, None)

    monkeypatch.setattr(jobs, "BroadcastEditor", FakeEditor)

    refreshed: list[uuid.UUID] = []

    async def fake_refresh(parent_id):
        refreshed.append(parent_id)

    monkeypatch.setattr(jobs, "refresh_parent_status", fake_refresh)
    audited: list[dict] = []

    async def fake_audit(**kwargs):
        audited.append(kwargs)

    monkeypatch.setattr(jobs, "write_audit_autocommit", fake_audit)
    return redis, snapshots, refreshed, audited


def test_run_job_edit_progress_and_final(monkeypatch):
    root = _bc(status=BroadcastStatus.sent)
    child = _bc(status=BroadcastStatus.sent, parent_id=root.id)
    redis, snapshots, refreshed, audited = _setup_runner(
        monkeypatch,
        action="edit",
        rows=[root, child],
        deliveries={root.id: 2, child.id: 12},
    )
    meta = _meta(root, [child], {root.id: 2, child.id: 12})
    job_id = uuid.UUID(meta["job_id"])
    redis.store[jobs._job_key(root.tenant_id, job_id)] = json.dumps(meta)

    asyncio.run(jobs._run_job(
        tenant_id=root.tenant_id, actor_user_id=uuid.uuid4(), job_id=job_id,
        root_id=root.id, broadcast_ids=[root.id, child.id],
        action="edit", new_text="новый",
    ))

    final = json.loads(redis.store[jobs._job_key(root.tenant_id, job_id)])
    assert final["status"] == "done"
    assert final["processed"] == 14
    assert final["edited"] == 14
    assert final["failed"] == 0

    # промежуточное сохранение на 10-й доставке — прогресс виден в UI
    intermediate = [s for s in snapshots if s.get("status") == "running"]
    assert any(s["processed"] == 10 for s in intermediate)

    assert refreshed == [root.id]
    assert audited[0]["action"] == "broadcast.edit"
    assert audited[0]["payload"]["processed"] == 14
    assert audited[0]["target_id"] == str(root.id)


def test_run_job_revoke_counts_deleted_and_errors(monkeypatch):
    root = _bc(status=BroadcastStatus.sent)
    redis, snapshots, refreshed, audited = _setup_runner(
        monkeypatch,
        action="revoke",
        rows=[root],
        deliveries={root.id: 4},
        failures={2},
    )
    meta = _meta(root, [], {root.id: 4})
    meta["action"] = "revoke"
    job_id = uuid.UUID(meta["job_id"])
    redis.store[jobs._job_key(root.tenant_id, job_id)] = json.dumps(meta)

    asyncio.run(jobs._run_job(
        tenant_id=root.tenant_id, actor_user_id=uuid.uuid4(), job_id=job_id,
        root_id=root.id, broadcast_ids=[root.id],
        action="revoke", new_text=None,
    ))

    final = json.loads(redis.store[jobs._job_key(root.tenant_id, job_id)])
    assert final["status"] == "done"
    assert final["deleted"] == 3
    assert final["failed"] == 1
    assert final["errors"][0]["chat"] == 1002
    assert audited[0]["action"] == "broadcast.revoke"
    assert refreshed == [root.id]
