"""Тесты per-tenant мьютекса фоновых job'ов (`services/job_lock.py`).

Проверяем:
- лок ставится как ``SET lock:{tenant}:{kind} <token> NX EX``;
- второй запуск по тому же тенанту/виду — busy (``JobLockBusy``);
- release снимает только свой токен, TTL истекает сам;
- лок снимается в finally фонового job'а, даже если job упал;
- API трёх сервисов (members/remove, uk-representatives/sync, admins/promote)
  отдают 409 на занятый лок.

Без реальных Redis/БД: Redis — in-memory stub, сессии — фейки
(как в test_login_throttle.py).
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("redis")

from app.api.v1.deps import (  # noqa: E402
    Principal,
    get_current_tenant,
    get_principal,
    get_session,
)
from app.db.models.core import UserRole  # noqa: E402
from app.services import job_lock, members_removal  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeRedis:
    """In-memory stub Redis: get/set(NX,EX)/eval/aclose + ручное время."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.now: float = 0.0
        self.closed = 0

    def _alive(self, key: str) -> bool:
        exp = self.expires.get(key)
        if exp is not None and exp <= self.now:
            self.store.pop(key, None)
            self.expires.pop(key, None)
            return False
        return key in self.store

    async def set(self, key, value, ex=None, nx=False):
        if nx and self._alive(key):
            return None
        self.store[key] = value
        if ex is None:
            self.expires.pop(key, None)
        else:
            self.expires[key] = self.now + ex
        return True

    async def get(self, key):
        return self.store.get(key) if self._alive(key) else None

    async def eval(self, script, numkeys, *keys_and_args):
        key, token = keys_and_args[0], keys_and_args[1]
        if self._alive(key) and self.store.get(key) == token:
            self.store.pop(key, None)
            self.expires.pop(key, None)
            return 1
        return 0

    async def aclose(self):
        self.closed += 1


class _BoomSessionFactory:
    def __call__(self, *args, **kwargs):
        raise RuntimeError("db down")


def _fake_redis_factory(redis: _FakeRedis):
    async def _factory():
        return redis

    return _factory


def _run(coro):
    return asyncio.run(coro)


def _key(tenant_id: uuid.UUID, kind: str) -> str:
    return f"lock:{tenant_id}:{kind}"


@pytest.fixture
def fake_redis(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(job_lock, "_new_redis", lambda: redis)
    return redis


# ── Unit: job_lock ───────────────────────────────────────────────────────


def test_acquire_sets_nx_lock_with_ttl(fake_redis):
    tid = uuid.uuid4()

    token = _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove"))

    key = _key(tid, "members_remove")
    assert token
    assert fake_redis.store[key] == token
    assert fake_redis.expires[key] == job_lock.DEFAULT_TTL_SECONDS
    assert job_lock.DEFAULT_TTL_SECONDS == 2 * 3600


def test_second_acquire_is_busy(fake_redis):
    tid = uuid.uuid4()

    first = _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove"))
    second = _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove"))

    assert first is not None
    assert second is None
    assert fake_redis.store[_key(tid, "members_remove")] == first


def test_acquire_or_raise_raises_busy(fake_redis):
    tid = uuid.uuid4()
    _run(job_lock.try_acquire(tenant_id=tid, kind="admins_promotion"))

    with pytest.raises(job_lock.JobLockBusy) as exc_info:
        _run(job_lock.acquire_or_raise(tenant_id=tid, kind="admins_promotion"))

    assert "уже выполняется" in str(exc_info.value)
    assert exc_info.value.tenant_id == tid
    assert exc_info.value.kind == "admins_promotion"


def test_locks_are_isolated_by_tenant_and_kind(fake_redis):
    tid_a, tid_b = uuid.uuid4(), uuid.uuid4()

    assert _run(job_lock.try_acquire(tenant_id=tid_a, kind="members_remove"))
    assert _run(job_lock.try_acquire(tenant_id=tid_b, kind="members_remove"))
    assert _run(job_lock.try_acquire(tenant_id=tid_a, kind="uk_representatives_sync"))
    assert _run(job_lock.try_acquire(tenant_id=tid_a, kind="members_remove")) is None


def test_release_removes_only_own_token(fake_redis):
    tid = uuid.uuid4()
    token = _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove"))

    assert _run(job_lock.release(tenant_id=tid, kind="members_remove", token="чужой")) is False
    assert fake_redis.store[_key(tid, "members_remove")] == token

    assert _run(job_lock.release(tenant_id=tid, kind="members_remove", token=token)) is True
    assert _key(tid, "members_remove") not in fake_redis.store


def test_release_without_token_is_noop(fake_redis):
    tid = uuid.uuid4()
    _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove"))

    assert _run(job_lock.release(tenant_id=tid, kind="members_remove", token=None)) is False
    assert _key(tid, "members_remove") in fake_redis.store


def test_lock_expires_by_ttl(fake_redis):
    tid = uuid.uuid4()
    _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove", ttl=60))

    fake_redis.now += 61
    assert _run(job_lock.try_acquire(tenant_id=tid, kind="members_remove")) is not None


def test_start_removal_busy_does_not_touch_db(fake_redis, monkeypatch):
    tid = uuid.uuid4()
    _run(job_lock.try_acquire(tenant_id=tid, kind=members_removal.KIND))

    async def _fail(*args, **kwargs):
        raise AssertionError("resolve_target_chats не должен вызываться при занятом локе")

    monkeypatch.setattr(members_removal, "resolve_target_chats", _fail)

    with pytest.raises(job_lock.JobLockBusy):
        _run(
            members_removal.start_removal(
                tenant_id=tid,
                actor_user_id=None,
                user_ids=[1],
                block=False,
                target={"kind": "all_active"},
            )
        )


def test_lock_released_when_job_fails(fake_redis, monkeypatch):
    tid, job_id = uuid.uuid4(), uuid.uuid4()
    token = _run(job_lock.try_acquire(tenant_id=tid, kind=members_removal.KIND))

    monkeypatch.setattr(members_removal, "_new_redis", _fake_redis_factory(fake_redis))
    monkeypatch.setattr(members_removal, "AsyncSessionLocal", _BoomSessionFactory())

    _run(
        members_removal._run_removal(
            tenant_id=tid,
            actor_user_id=None,
            job_id=job_id,
            user_ids=[1],
            block=False,
            chats=[],
            lock_token=token,
        )
    )

    assert _key(tid, members_removal.KIND) not in fake_redis.store
    meta = fake_redis.store[members_removal._job_key(tid, job_id)]
    assert '"status": "failed"' in meta
    assert "db down" in meta


# ── Интеграция: API отдаёт 409 на занятый лок ────────────────────────────

_REGION_CASES = [
    (
        "/api/v1/region/members/remove",
        {"user_ids": [1], "target": {"kind": "all_active"}},
    ),
    ("/api/v1/region/uk-representatives/sync", {}),
    (
        "/api/v1/region/admins/promote",
        {"user_ids": [1], "preset": "moderator", "target": {"kind": "all_active"}},
    ),
]


@pytest.fixture
def api_client(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    tid = uuid.uuid4()

    async def _principal():
        return Principal(
            user_id=uuid.uuid4(), tenant_id=tid, role=UserRole.tenant_admin
        )

    async def _tenant():
        return SimpleNamespace(id=tid, slug="demo")

    async def _session():
        return SimpleNamespace()

    app.dependency_overrides[get_principal] = _principal
    app.dependency_overrides[get_current_tenant] = _tenant
    app.dependency_overrides[get_session] = _session
    try:
        yield TestClient(app), tid
    finally:
        app.dependency_overrides.pop(get_principal, None)
        app.dependency_overrides.pop(get_current_tenant, None)
        app.dependency_overrides.pop(get_session, None)


def test_region_jobs_return_409_when_lock_busy(api_client, monkeypatch):
    client, _ = api_client

    async def _busy(*, tenant_id, kind, ttl=job_lock.DEFAULT_TTL_SECONDS):
        return None

    monkeypatch.setattr(job_lock, "try_acquire", _busy)

    for path, body in _REGION_CASES:
        response = client.post(path, json=body)
        assert response.status_code == 409, path
        assert "уже выполняется" in response.json()["detail"]
