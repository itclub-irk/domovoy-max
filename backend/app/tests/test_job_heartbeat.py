"""Тесты heartbeat долгих job'ов и reaper'а осиротевших запусков.

Покрытие (`services/job_heartbeat.py`):
- `beat()` пишет JSON с tenant/kind/job/lock_token/meta_key/updated_at и TTL
  `job_heartbeat_stale_sec * 4`;
- `JobHeartbeat.start/stop` ставит ключ, на выходе удаляет; свой клиент
  закрывает, переданный — нет;
- reaper переводит мету протухшего heartbeat в `failed`, пишет audit
  `job.reap`, снимает лок и удаляет heartbeat;
- живой heartbeat не трогается, терминальная мета не перезаписывается;
- битый heartbeat удаляется без audit, отсутствующая мета — orphan.

Redis — in-memory stub, audit и job_lock подменяются monkeypatch'ем.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("redis")

from app.config import settings  # noqa: E402
from app.services import job_heartbeat as jh  # noqa: E402


# ── Фейковый Redis ───────────────────────────────────────────────────────


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.deleted: list[str] = []
        self.closed = 0

    async def set(self, key, value, ex=None, nx=False):
        self.store[key] = value
        if ex is None:
            self.expires.pop(key, None)
        else:
            self.expires[key] = float(ex)
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if self.store.pop(key, None) is not None:
                removed += 1
            self.expires.pop(key, None)
            self.deleted.append(key)
        return removed

    async def scan_iter(self, match=None, count=None):
        prefix = (match or "").rstrip("*")
        for key in list(self.store):
            if key.startswith(prefix):
                yield key

    async def aclose(self):
        self.closed += 1


def _run(coro):
    return asyncio.run(coro)


NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _hb_payload(
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    kind: str = "members_remove",
    updated_at: datetime | None = None,
    lock_token: str | None = None,
    meta_key: str | None = None,
) -> str:
    return json.dumps(
        {
            "kind": kind,
            "tenant": str(tenant_id),
            "job": str(job_id),
            "lock_token": lock_token,
            "meta_key": meta_key or f"job:{tenant_id}:{kind}:{job_id}",
            "updated_at": (updated_at or NOW).isoformat(),
        },
        ensure_ascii=False,
    )


@pytest.fixture
def audit_calls(monkeypatch):
    calls: list[dict] = []

    async def _audit(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(jh, "write_audit_autocommit", _audit)
    return calls


@pytest.fixture
def released(monkeypatch):
    calls: list[dict] = []

    async def _release(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(jh.job_lock, "release", _release)
    return calls


# ── beat / stop ──────────────────────────────────────────────────────────


def test_beat_writes_json_with_ttl():
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()

    _run(
        jh.beat(
            redis,
            tenant_id=tid,
            kind="members_remove",
            job_id=jid,
            lock_token="tok",
            meta_key="custom:key",
        )
    )

    key = jh.heartbeat_key(tid, "members_remove", jid)
    assert key == f"job:hb:{tid}:members_remove:{jid}"
    payload = json.loads(redis.store[key])
    assert payload["kind"] == "members_remove"
    assert payload["tenant"] == str(tid)
    assert payload["job"] == str(jid)
    assert payload["lock_token"] == "tok"
    assert payload["meta_key"] == "custom:key"
    assert payload["updated_at"]
    assert redis.expires[key] == settings.job_heartbeat_stale_sec * 4


def test_beat_default_meta_key_matches_job_convention():
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()

    _run(jh.beat(redis, tenant_id=tid, kind="broadcast_edit", job_id=jid))

    payload = json.loads(redis.store[jh.heartbeat_key(tid, "broadcast_edit", jid)])
    assert payload["meta_key"] == f"job:{tid}:broadcast_edit:{jid}"
    assert payload["lock_token"] is None


def test_stop_deletes_heartbeat_key():
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    key = jh.heartbeat_key(tid, "members_remove", jid)
    redis.store[key] = "x"

    _run(jh.stop(redis, tenant_id=tid, kind="members_remove", job_id=jid))

    assert key not in redis.store


# ── JobHeartbeat lifecycle ───────────────────────────────────────────────


def test_job_heartbeat_start_stop_creates_and_removes_key():
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb = jh.heartbeat(
        tenant_id=tid,
        kind="members_remove",
        job_id=jid,
        interval=3600,
        redis=redis,
    )

    async def _scenario():
        await hb.start()
        key = jh.heartbeat_key(tid, "members_remove", jid)
        assert key in redis.store  # первый такт — синхронно в start()
        await hb.stop()
        assert key not in redis.store

    _run(_scenario())
    assert redis.closed == 0  # переданный клиент не закрываем


def test_job_heartbeat_closes_own_client(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(jh, "_new_redis", lambda: redis)
    hb = jh.heartbeat(
        tenant_id=uuid.uuid4(), kind="admins_promotion", job_id=uuid.uuid4(), interval=3600
    )

    async def _scenario():
        await hb.start()
        await hb.stop()

    _run(_scenario())
    assert redis.closed == 1
    assert hb._redis is None


def test_job_heartbeat_stop_is_safe_before_start():
    hb = jh.heartbeat(
        tenant_id=uuid.uuid4(), kind="members_remove", job_id=uuid.uuid4(), interval=1
    )

    _run(hb.stop())  # не должен падать и не должен ходить в Redis
    assert hb._redis is None


# ── reaper ───────────────────────────────────────────────────────────────


def test_reaper_marks_stale_job_failed_releases_lock_and_audits(
    audit_calls, released
):
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb_key = jh.heartbeat_key(tid, "members_remove", jid)
    meta_key = f"job:{tid}:members_remove:{jid}"
    redis.store[hb_key] = _hb_payload(
        tid,
        jid,
        updated_at=NOW - timedelta(minutes=10),
        lock_token="lock-token",
        meta_key=meta_key,
    )
    redis.store[meta_key] = json.dumps({"status": "running", "progress": 40})

    reaped = _run(jh.reap_stale_jobs(now=NOW, redis=redis))

    assert reaped == [{"tenant": str(tid), "kind": "members_remove", "job": str(jid)}]
    meta = json.loads(redis.store[meta_key])
    assert meta["status"] == "failed"
    assert meta["error"] == "process died"
    assert meta["finished_at"] == NOW.isoformat()
    assert meta["progress"] == 40  # остальные поля сохранены
    assert redis.expires[meta_key] == jh.META_TTL_SECONDS
    assert hb_key not in redis.store
    assert released == [
        {"tenant_id": tid, "kind": "members_remove", "token": "lock-token"}
    ]
    assert len(audit_calls) == 1
    audit = audit_calls[0]
    assert audit["action"] == "job.reap"
    assert audit["tenant_id"] == tid
    assert audit["actor_user_id"] is None
    assert audit["target_type"] == "members_remove"
    assert audit["target_id"] == str(jid)
    assert audit["payload"]["error"] == "process died"
    assert audit["payload"]["meta_key"] == meta_key


def test_reaper_ignores_fresh_heartbeat(audit_calls, released):
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb_key = jh.heartbeat_key(tid, "members_remove", jid)
    meta_key = f"job:{tid}:members_remove:{jid}"
    redis.store[hb_key] = _hb_payload(
        tid, jid, updated_at=NOW - timedelta(seconds=5), lock_token="t", meta_key=meta_key
    )
    redis.store[meta_key] = json.dumps({"status": "running"})

    assert _run(jh.reap_stale_jobs(now=NOW, redis=redis)) == []

    assert hb_key in redis.store
    assert json.loads(redis.store[meta_key])["status"] == "running"
    assert audit_calls == []
    assert released == []


def test_reaper_does_not_overwrite_terminal_meta(audit_calls, released):
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb_key = jh.heartbeat_key(tid, "members_remove", jid)
    meta_key = f"job:{tid}:members_remove:{jid}"
    redis.store[hb_key] = _hb_payload(
        tid, jid, updated_at=NOW - timedelta(hours=1), lock_token=None, meta_key=meta_key
    )
    done_meta = json.dumps({"status": "done", "result": {"ok": True}})
    redis.store[meta_key] = done_meta

    assert _run(jh.reap_stale_jobs(now=NOW, redis=redis)) == []

    assert redis.store[meta_key] == done_meta
    assert hb_key not in redis.store  # осиротевший heartbeat подчищен
    assert audit_calls == []
    assert released == []


def test_reaper_handles_missing_meta_as_orphan(audit_calls, released):
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb_key = jh.heartbeat_key(tid, "uk_representatives_sync", jid)
    redis.store[hb_key] = _hb_payload(
        tid, jid, kind="uk_representatives_sync", updated_at=NOW - timedelta(hours=1)
    )

    assert _run(jh.reap_stale_jobs(now=NOW, redis=redis)) == []

    assert hb_key not in redis.store
    assert audit_calls == []


def test_reaper_deletes_corrupted_heartbeat(audit_calls, released):
    redis = _FakeRedis()
    redis.store["job:hb:broken"] = "not-json"

    assert _run(jh.reap_stale_jobs(now=NOW, redis=redis)) == []

    assert "job:hb:broken" not in redis.store
    assert audit_calls == []


def test_reaper_survives_lock_release_failure(monkeypatch, audit_calls):
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb_key = jh.heartbeat_key(tid, "members_remove", jid)
    meta_key = f"job:{tid}:members_remove:{jid}"
    redis.store[hb_key] = _hb_payload(
        tid, jid, updated_at=NOW - timedelta(hours=1), lock_token="t", meta_key=meta_key
    )
    redis.store[meta_key] = json.dumps({"status": "running"})

    async def _boom(**kwargs):
        raise RuntimeError("redis down")

    monkeypatch.setattr(jh.job_lock, "release", _boom)

    reaped = _run(jh.reap_stale_jobs(now=NOW, redis=redis))

    assert len(reaped) == 1  # лок не снят — но job всё равно помечен
    assert hb_key not in redis.store


def test_reaper_naive_timestamp_is_treated_as_utc(audit_calls, released):
    """`updated_at` без tz (руками положенный ключ) сравнивается как UTC."""
    redis = _FakeRedis()
    tid, jid = uuid.uuid4(), uuid.uuid4()
    hb_key = jh.heartbeat_key(tid, "members_remove", jid)
    meta_key = f"job:{tid}:members_remove:{jid}"
    naive = (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    redis.store[hb_key] = json.dumps(
        {
            "kind": "members_remove",
            "tenant": str(tid),
            "job": str(jid),
            "lock_token": None,
            "meta_key": meta_key,
            "updated_at": naive,
        }
    )
    redis.store[meta_key] = json.dumps({"status": "running"})

    reaped = _run(jh.reap_stale_jobs(now=NOW, redis=redis))

    assert len(reaped) == 1
    assert json.loads(redis.store[meta_key])["status"] == "failed"
