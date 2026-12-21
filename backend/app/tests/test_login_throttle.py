"""Тесты защиты от перебора на /auth/login.

Два слоя:
- app.services.login_throttle — счётчики неудач и блокировка в Redis;
- POST /auth/login — интеграция: 10 неудач пароля → 429, 5 неудач кода 2FA
  → 429, сброс при успехе, fail-open при недоступном Redis.

Без реальных БД/Redis: Redis — in-memory stub с TTL, сессия — фейк,
зависимости FastAPI подменяются через dependency_overrides.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from app.api.v1 import auth as auth_module  # noqa: E402
from app.api.v1.deps import get_redis, get_session  # noqa: E402
from app.db.models.core import UserRole  # noqa: E402
from app.services import login_throttle as throttle  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeRedis:
    """In-memory stub Redis с эмуляцией TTL (время двигается вручную)."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.expires: dict[str, float] = {}
        self.now: float = 0.0

    def _alive(self, key: str) -> bool:
        exp = self.expires.get(key)
        if exp is not None and exp <= self.now:
            self.store.pop(key, None)
            self.expires.pop(key, None)
            return False
        return key in self.store

    async def incr(self, key):
        self._alive(key)
        value = int(self.store.get(key, 0)) + 1
        self.store[key] = str(value)
        return value

    async def expire(self, key, seconds):
        if not self._alive(key):
            return False
        self.expires[key] = self.now + seconds
        return True

    async def set(self, key, value, ex=None):
        self.store[key] = value
        if ex is None:
            self.expires.pop(key, None)
        else:
            self.expires[key] = self.now + ex
        return True

    async def ttl(self, key):
        if not self._alive(key):
            return -2
        exp = self.expires.get(key)
        if exp is None:
            return -1
        return max(1, int(exp - self.now))

    async def delete(self, *keys):
        removed = 0
        for key in keys:
            if self._alive(key):
                removed += 1
            self.store.pop(key, None)
            self.expires.pop(key, None)
        return removed

    async def get(self, key):
        self._alive(key)
        return self.store.get(key)


class _BrokenRedis:
    """Redis, у которого любая команда падает как при обрыве соединения."""

    async def incr(self, key):
        raise ConnectionError("redis down")

    async def expire(self, key, seconds):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None):
        raise ConnectionError("redis down")

    async def ttl(self, key):
        raise ConnectionError("redis down")

    async def delete(self, *keys):
        raise ConnectionError("redis down")


class _FakeResult:
    def __init__(self, users, tenant):
        self._users = list(users)
        self._tenant = tenant

    def scalars(self):
        return self

    def all(self):
        return list(self._users)

    def scalar_one_or_none(self):
        return self._tenant


class _FakeSession:
    def __init__(self, users, tenant):
        self._result = _FakeResult(users, tenant)
        self.commits = 0

    async def execute(self, stmt):
        return self._result

    async def commit(self):
        self.commits += 1


def _run(coro):
    return asyncio.run(coro)


def _make_user(*, totp_enabled: bool = False, totp_secret: str | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        email="user@example.com",
        password_hash="secret",
        role=UserRole.tenant_admin,
        is_active=True,
        totp_enabled=totp_enabled,
        totp_secret=totp_secret,
        last_login_at=None,
    )


# ── Фикстуры интеграционных тестов ───────────────────────────────────────


def _make_harness(monkeypatch, *, totp_enabled: bool = False):
    from fastapi.testclient import TestClient

    from app.main import app

    redis = _FakeRedis()
    user = _make_user(
        totp_enabled=totp_enabled,
        totp_secret="SECRET" if totp_enabled else None,
    )
    tenant = SimpleNamespace(slug="demo")
    session = _FakeSession([user], tenant)

    monkeypatch.setattr(
        auth_module, "verify_password", lambda plain, hashed: bool(hashed) and plain == hashed
    )
    monkeypatch.setattr(auth_module, "verify_totp", lambda secret, code: code == "123456")
    monkeypatch.setattr(auth_module, "create_token", lambda **kwargs: "tok")

    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_session] = lambda: session
    return SimpleNamespace(app=app, client=TestClient(app), redis=redis, user=user, session=session)


@pytest.fixture
def harness(monkeypatch):
    h = _make_harness(monkeypatch)
    try:
        yield h
    finally:
        h.app.dependency_overrides.pop(get_redis, None)
        h.app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def harness_2fa(monkeypatch):
    h = _make_harness(monkeypatch, totp_enabled=True)
    try:
        yield h
    finally:
        h.app.dependency_overrides.pop(get_redis, None)
        h.app.dependency_overrides.pop(get_session, None)


def _login(client, *, password="wrong", totp=None):
    payload = {"email": "user@example.com", "password": password}
    if totp is not None:
        payload["totp"] = totp
    return client.post(
        "/api/v1/auth/login",
        json=payload,
        headers={"X-Requested-With": "XMLHttpRequest"},
    )


# ── Интеграция: пароль ───────────────────────────────────────────────────


def test_password_lockout_on_tenth_failure(harness):
    for _ in range(9):
        assert _login(harness.client).status_code == 401

    response = _login(harness.client)
    assert response.status_code == 429
    detail = response.json()["detail"]
    assert "Слишком много неудачных попыток входа" in detail
    assert "UTC" in detail
    assert response.headers["Retry-After"] == "900"


def test_correct_password_rejected_while_locked(harness):
    for _ in range(10):
        _login(harness.client)
    assert _login(harness.client, password="secret").status_code == 429


def test_successful_login_resets_failure_counter(harness):
    for _ in range(5):
        assert _login(harness.client).status_code == 401
    assert _login(harness.client, password="secret").status_code == 200

    for _ in range(9):
        assert _login(harness.client).status_code == 401
    assert _login(harness.client).status_code == 429


def test_fail_open_when_redis_unavailable(harness):
    harness.app.dependency_overrides[get_redis] = lambda: _BrokenRedis()

    for _ in range(12):
        assert _login(harness.client).status_code == 401
    assert _login(harness.client, password="secret").status_code == 200


# ── Интеграция: код 2FA ──────────────────────────────────────────────────


def test_twofa_lockout_after_five_failures(harness_2fa):
    for _ in range(4):
        response = _login(harness_2fa.client, password="secret", totp="000000")
        assert response.status_code == 400
        assert response.json()["detail"] == "Неверный код 2FA"

    response = _login(harness_2fa.client, password="secret", totp="000000")
    assert response.status_code == 429
    assert "кода 2FA" in response.json()["detail"]
    assert response.headers["Retry-After"] == "900"

    blocked = _login(harness_2fa.client, password="secret", totp="123456")
    assert blocked.status_code == 429


def test_twofa_success_resets_failure_counter(harness_2fa):
    for _ in range(4):
        assert (
            _login(harness_2fa.client, password="secret", totp="000000").status_code == 400
        )
    assert _login(harness_2fa.client, password="secret", totp="123456").status_code == 200


def test_missing_totp_is_not_counted_as_failure(harness_2fa):
    for _ in range(6):
        response = _login(harness_2fa.client, password="secret")
        assert response.status_code == 401
        assert response.json()["detail"] == "Требуется код 2FA"

    assert _login(harness_2fa.client, password="secret", totp="123456").status_code == 200


# ── Unit: login_throttle ─────────────────────────────────────────────────


def test_policy_parameters():
    assert throttle.PASSWORD_POLICY.max_fails == 10
    assert throttle.PASSWORD_POLICY.lock_seconds == 900
    assert throttle.PASSWORD_POLICY.window_seconds == 900
    assert throttle.TWOFA_POLICY.max_fails == 5
    assert throttle.TWOFA_POLICY.lock_seconds == 900


def test_register_failure_locks_at_threshold():
    redis = _FakeRedis()
    for _ in range(9):
        remaining = _run(
            throttle.register_failure(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
            )
        )
        assert remaining == 0

    remaining = _run(
        throttle.register_failure(
            redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
        )
    )
    assert remaining == 900
    assert (
        _run(
            throttle.lock_remaining(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
            )
        )
        == 900
    )


def test_lock_is_isolated_by_ip():
    redis = _FakeRedis()
    for _ in range(10):
        _run(
            throttle.register_failure(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
            )
        )

    assert (
        _run(
            throttle.lock_remaining(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
            )
        )
        > 0
    )
    assert (
        _run(
            throttle.lock_remaining(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.2"
            )
        )
        == 0
    )


def test_email_key_is_case_insensitive():
    redis = _FakeRedis()
    for _ in range(9):
        _run(
            throttle.register_failure(
                redis, throttle.PASSWORD_POLICY, email="USER@example.com", ip="10.0.0.1"
            )
        )
    remaining = _run(
        throttle.register_failure(
            redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
        )
    )
    assert remaining == 900


def test_lock_expires_after_ttl():
    redis = _FakeRedis()
    for _ in range(10):
        _run(
            throttle.register_failure(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
            )
        )

    redis.now += 901
    assert (
        _run(
            throttle.lock_remaining(
                redis, throttle.PASSWORD_POLICY, email="user@example.com", ip="10.0.0.1"
            )
        )
        == 0
    )
