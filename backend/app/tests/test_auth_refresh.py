"""Тесты ротации/отзыва refresh-токенов и guard'а повторного /2fa/setup.

Покрытие:
- refresh отдаётся httpOnly-cookie, в теле ответа его нет;
- атрибуты cookie: HttpOnly, Secure, SameSite=Lax, Path=/api/v1/auth, Max-Age;
- /auth/refresh читает cookie, гасит предъявленный jti и выдаёт новую пару;
- без cookie → 401; без CSRF-заголовка `X-Requested-With` → 403;
- повтор погашенного refresh → 401 + отзыв всех сессий (reuse detection);
- /auth/logout гасит свой refresh и очищает cookie;
- смена пароля / reset-password админом / деактивация → отзыв всех refresh;
- легаси refresh без jti (выдан до деплоя) работает и ротируется в новую схему;
- Redis недоступен → fail-open (refresh проходит), как в login_throttle;
- /2fa/setup при включённой 2FA требует текущий код (403 без/с неверным).

Без реальных БД/Redis: Redis — in-memory stub, сессия — фейк с очередью
результатов на запрос, зависимости FastAPI подменяются dependency_overrides.
TestClient ходит по https://testserver, иначе браузерный cookie-jar не станет
отправлять Secure-cookie обратно.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import jwt
import pytest

pytest.importorskip("sqlalchemy")

from app.api.v1 import auth as auth_module  # noqa: E402
from app.api.v1 import users as users_module  # noqa: E402
from app.api.v1.deps import Principal, get_redis, get_session  # noqa: E402
from app.config import settings  # noqa: E402
from app.db.models.core import UserRole  # noqa: E402
from app.services import refresh_tokens  # noqa: E402
from app.services.auth import create_token, decode_token  # noqa: E402
from app.services.auth_cookies import (  # noqa: E402
    REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_PATH,
)

API = "/api/v1"
CSRF = {"X-Requested-With": "XMLHttpRequest"}


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeRedis:
    """In-memory stub Redis: get/set(nx/ex)/incr/ttl/expire/delete."""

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

    async def get(self, key):
        self._alive(key)
        return self.store.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and self._alive(key):
            return None
        self.store[key] = value
        if ex is None:
            self.expires.pop(key, None)
        else:
            self.expires[key] = self.now + ex
        return True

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


class _BrokenRedis:
    """Redis, у которого любая команда падает как при обрыве соединения."""

    async def get(self, key):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None, nx=False):
        raise ConnectionError("redis down")

    async def incr(self, key):
        raise ConnectionError("redis down")

    async def expire(self, key, seconds):
        raise ConnectionError("redis down")

    async def ttl(self, key):
        raise ConnectionError("redis down")

    async def delete(self, *keys):
        raise ConnectionError("redis down")


class _FakeResult:
    def __init__(self, item):
        self._item = item

    def scalars(self):
        return self

    def all(self):
        if isinstance(self._item, list):
            return list(self._item)
        return [self._item] if self._item is not None else []

    def scalar_one_or_none(self):
        if isinstance(self._item, list):
            return self._item[0] if self._item else None
        return self._item

    def first(self):
        return self.scalar_one_or_none()


class _FakeSession:
    """Сессия-фейк: `script()` задаёт, что вернут следующие execute()."""

    def __init__(self):
        self.queue: list = []
        self.commits = 0
        self.added: list = []

    def script(self, *results) -> None:
        self.queue = list(results)

    async def execute(self, stmt):
        return _FakeResult(self.queue.pop(0) if self.queue else None)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        return None

    def add(self, obj):
        self.added.append(obj)


def _run(coro):
    return asyncio.run(coro)


def _set_cookie_value(response) -> str | None:
    """Значение refresh из Set-Cookie ответа (когда в jar уже два кандидата)."""
    raw = response.headers.get("set-cookie") or ""
    match = re.search(rf"{REFRESH_COOKIE_NAME}=([^;]+)", raw)
    return match.group(1) if match else None


def _make_user(
    *, totp_enabled: bool = False, totp_secret: str | None = None,
    must_change_password: bool = False,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        email="user@example.com",
        password_hash="secret",
        role=UserRole.tenant_admin,
        is_active=True,
        totp_enabled=totp_enabled,
        totp_secret=totp_secret,
        must_change_password=must_change_password,
        last_login_at=None,
        created_at=datetime.now(tz=timezone.utc),
    )


# ── Фикстуры ─────────────────────────────────────────────────────────────


class _Env(SimpleNamespace):
    def login(self):
        return self.client.post(
            f"{API}/auth/login",
            json={"email": "user@example.com", "password": "secret"},
            headers=CSRF,
        )

    def refresh(self, **kwargs):
        """Refresh по cookie из jar; тело не передаём."""
        return self.client.post(f"{API}/auth/refresh", headers=CSRF, **kwargs)

    def logout(self, **kwargs):
        return self.client.post(f"{API}/auth/logout", headers=CSRF, **kwargs)

    def refresh_cookie(self) -> str | None:
        return self.client.cookies.get(REFRESH_COOKIE_NAME)

    def set_refresh_cookie(self, token: str) -> None:
        # host-only cookie (domain="") — так httpx-cookiejar гарантированно
        # отправляет его на testserver; перед этим чистим старые значения.
        self.client.cookies.clear()
        self.client.cookies.set(
            REFRESH_COOKIE_NAME, token, path=REFRESH_COOKIE_PATH
        )

    def bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def env(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(settings, "jwt_secret", "test-secret")
    monkeypatch.setattr(
        auth_module, "verify_password", lambda plain, hashed: bool(hashed) and plain == hashed
    )
    monkeypatch.setattr(auth_module, "hash_password", lambda plain: f"hash:{plain}")
    monkeypatch.setattr(auth_module, "verify_totp", lambda secret, code: code == "123456")

    redis = _FakeRedis()
    session = _FakeSession()
    user = _make_user()
    tenant = SimpleNamespace(slug="demo")

    app.dependency_overrides[get_redis] = lambda: redis
    app.dependency_overrides[get_session] = lambda: session
    try:
        yield _Env(
            app=app,
            # https обязателен: иначе cookie-jar не отправит Secure-cookie.
            client=TestClient(app, base_url="https://testserver"),
            redis=redis,
            session=session,
            user=user,
            tenant=tenant,
        )
    finally:
        app.dependency_overrides.pop(get_redis, None)
        app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def env_2fa(env):
    env.user.totp_enabled = True
    env.user.totp_secret = "CURRENT-SECRET"
    return env


def _access_for(user) -> str:
    return create_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role.value,
        token_type="access",
    )


def _legacy_refresh(user) -> str:
    """Refresh в формате до деплоя ротации: без jti и без ver."""
    now = int(time.time())
    payload = {
        "sub": str(user.id),
        "tenant_id": str(user.tenant_id),
        "role": "tenant_admin",
        "type": "refresh",
        "iat": now,
        "exp": now + 3600,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


# ── Ротация ──────────────────────────────────────────────────────────────


def test_login_sets_httponly_refresh_cookie_and_omits_it_from_body(env):
    env.session.script(env.user, env.tenant)
    response = env.login()

    assert response.status_code == 200
    body = response.json()
    assert "refresh" not in body, "refresh не должен уходить в JS-читаемое тело"
    assert body["access"]

    cookie = env.refresh_cookie()
    assert cookie and decode_token(cookie, expected_type="refresh")["type"] == "refresh"

    set_cookie = response.headers["set-cookie"].lower()
    assert f"path={REFRESH_COOKIE_PATH}" in set_cookie
    assert "httponly" in set_cookie
    assert "secure" in set_cookie
    assert "samesite=lax" in set_cookie
    assert "max-age=604800" in set_cookie  # jwt_refresh_ttl_days=7


def test_refresh_rotates_pair_and_revokes_old_jti(env):
    env.session.script(env.user, env.tenant)
    env.login()
    old_token = env.refresh_cookie()
    old_jti = decode_token(old_token, expected_type="refresh")["jti"]

    env.session.script(env.user, env.tenant)
    response = env.refresh()

    assert response.status_code == 200
    body = response.json()
    assert body["access"]
    assert "refresh" not in body
    new_token = env.refresh_cookie()
    assert new_token and new_token != old_token
    new_data = decode_token(new_token, expected_type="refresh")
    assert new_data["jti"] != old_jti
    assert new_data["ver"] == 0
    assert (
        env.redis.store[f"auth:refresh:revoked:{old_jti}"]
        == refresh_tokens.REVOKED_ROTATED
    )


def test_reuse_of_rotated_refresh_revokes_all_sessions(env):
    env.session.script(env.user, env.tenant)
    env.login()
    first = env.refresh_cookie()
    env.session.script(env.user, env.tenant)
    env.refresh()
    rotated = env.refresh_cookie()

    # Повторно предъявляем погашенный токен из cookie.
    env.set_refresh_cookie(first)
    reuse = env.refresh()

    assert reuse.status_code == 401
    assert "reuse" in reuse.json()["detail"].lower()
    assert env.redis.store[f"auth:refresh:epoch:{env.user.id}"] == "1"

    # Свежий refresh (ver=0) тоже мёртв: эпоха пользователя поднята.
    env.set_refresh_cookie(rotated)
    dead = env.refresh()
    assert dead.status_code == 401
    assert "revoked" in dead.json()["detail"].lower()


def test_refresh_without_cookie_is_401(env):
    env.client.cookies.clear()

    response = env.refresh()

    assert response.status_code == 401
    assert "cookie" in response.json()["detail"].lower()


def test_refresh_without_csrf_header_is_403(env):
    env.session.script(env.user, env.tenant)
    env.login()

    response = env.client.post(f"{API}/auth/refresh")

    assert response.status_code == 403
    assert "X-Requested-With" in response.json()["detail"]


def test_logout_without_csrf_header_is_403(env):
    assert env.client.post(f"{API}/auth/logout").status_code == 403


def test_login_without_csrf_header_is_403(env):
    response = env.client.post(
        f"{API}/auth/login", json={"email": "user@example.com", "password": "secret"}
    )
    assert response.status_code == 403


def test_unknown_refresh_signature_is_401(env):
    env.set_refresh_cookie("not-a-jwt")
    assert env.refresh().status_code == 401


def test_logout_revokes_only_its_own_refresh_and_clears_cookie(env):
    env.session.script(env.user, env.tenant)
    env.login()
    first = env.refresh_cookie()

    response = env.logout()
    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert env.refresh_cookie() in (None, "")

    # Cookie удалена клиентом — предъявляем токен руками: он погашен.
    env.set_refresh_cookie(first)
    assert env.refresh().status_code == 401
    # Logout не считается кражей: эпоха не поднята, другие сессии живы.
    assert f"auth:refresh:epoch:{env.user.id}" not in env.redis.store

    env.client.cookies.clear()
    env.session.script(env.user, env.tenant)
    env.login()
    env.session.script(env.user, env.tenant)
    assert env.refresh().status_code == 200


def test_logout_is_idempotent_for_broken_token(env):
    env.set_refresh_cookie("garbage")
    response = env.logout()
    assert response.status_code == 204


# ── Массовая инвалидация ─────────────────────────────────────────────────


def test_change_password_revokes_all_refresh_tokens(env):
    token = _access_for(env.user)
    env.session.script(env.user)

    response = env.client.post(
        f"{API}/auth/change-password",
        json={"current_password": "secret", "new_password": "new-password-1"},
        headers=env.bearer(token),
    )
    assert response.status_code == 204
    assert env.redis.store[f"auth:refresh:epoch:{env.user.id}"] == "1"

    issued_before = create_token(
        user_id=env.user.id,
        tenant_id=env.user.tenant_id,
        role=env.user.role.value,
        token_type="refresh",
        refresh_epoch=0,
    )
    env.set_refresh_cookie(issued_before)
    assert env.refresh().status_code == 401


def test_login_after_revocation_embeds_current_epoch(env):
    env.redis.store[f"auth:refresh:epoch:{env.user.id}"] = "3"

    env.session.script(env.user, env.tenant)
    env.login()

    assert decode_token(env.refresh_cookie(), expected_type="refresh")["ver"] == 3
    env.session.script(env.user, env.tenant)
    assert env.refresh().status_code == 200


def test_admin_reset_password_revokes_user_sessions(env):
    actor = Principal(
        user_id=uuid.uuid4(), tenant_id=env.user.tenant_id, role=UserRole.superadmin
    )
    env.session.script(env.user)

    result = _run(
        users_module.reset_password(
            user_id=env.user.id, actor=actor, session=env.session, redis=env.redis
        )
    )

    assert result.user_id == env.user.id
    assert result.temporary_password
    assert env.redis.store[f"auth:refresh:epoch:{env.user.id}"] == "1"


def test_user_deactivation_revokes_sessions(env):
    actor = Principal(
        user_id=uuid.uuid4(), tenant_id=env.user.tenant_id, role=UserRole.superadmin
    )
    env.session.script(env.user)

    out = _run(
        users_module.update_user(
            user_id=env.user.id,
            payload=users_module.UserUpdate(is_active=False),
            actor=actor,
            session=env.session,
            redis=env.redis,
        )
    )

    assert out.is_active is False
    assert env.redis.store[f"auth:refresh:epoch:{env.user.id}"] == "1"


# ── Совместимость и деградация ───────────────────────────────────────────


def test_legacy_refresh_without_jti_is_rotated_into_new_schema(env):
    legacy = _legacy_refresh(env.user)
    env.set_refresh_cookie(legacy)
    env.session.script(env.user, env.tenant)

    response = env.refresh()

    assert response.status_code == 200
    new_data = decode_token(_set_cookie_value(response), expected_type="refresh")
    assert new_data["jti"]
    assert new_data["ver"] == 0

    # Легаси-токен погашен по хэшу: повтор — 401 (и это reuse detection).
    env.set_refresh_cookie(legacy)
    assert env.refresh().status_code == 401


def test_legacy_refresh_dies_after_mass_revocation(env):
    legacy = _legacy_refresh(env.user)
    env.redis.store[f"auth:refresh:epoch:{env.user.id}"] = "1"
    env.set_refresh_cookie(legacy)

    assert env.refresh().status_code == 401


def test_refresh_fail_open_when_redis_unavailable(env):
    env.app.dependency_overrides[get_redis] = lambda: _BrokenRedis()

    env.session.script(env.user, env.tenant)
    pair = env.login()
    assert pair.status_code == 200

    env.session.script(env.user, env.tenant)
    response = env.refresh()
    assert response.status_code == 200
    assert response.json()["access"]
    assert env.refresh_cookie()


def test_redis_outage_does_not_invalidate_live_sessions(env):
    """Задокументированная цена fail-open: отзыв не записался — токен доживает.

    Проверяем именно то поведение, ради которого выбран fail-open: падение
    Redis не выкидывает всех (в т.ч. «погашенный» в аварии токен проходит).
    """
    env.session.script(env.user, env.tenant)
    env.login()
    first = env.refresh_cookie()
    env.session.script(env.user, env.tenant)
    env.refresh()  # штатная ротация, jti погашен в Redis

    env.app.dependency_overrides[get_redis] = lambda: _BrokenRedis()
    env.set_refresh_cookie(first)
    env.session.script(env.user, env.tenant)
    assert env.refresh().status_code == 200


# ── /2fa/setup: guard при включённой 2FA ───────────────────────────────


def test_setup_2fa_with_enabled_2fa_requires_code(env_2fa):
    token = _access_for(env_2fa.user)
    env_2fa.session.script(env_2fa.user)

    response = env_2fa.client.post(f"{API}/auth/2fa/setup", headers=env_2fa.bearer(token))

    assert response.status_code == 403
    assert "нужен текущий код" in response.json()["detail"]
    assert env_2fa.user.totp_enabled is True
    assert env_2fa.user.totp_secret == "CURRENT-SECRET"


def test_setup_2fa_with_enabled_2fa_rejects_wrong_code(env_2fa):
    token = _access_for(env_2fa.user)
    env_2fa.session.script(env_2fa.user)

    response = env_2fa.client.post(
        f"{API}/auth/2fa/setup", json={"totp": "000000"}, headers=env_2fa.bearer(token)
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "Неверный код 2FA"
    assert env_2fa.user.totp_enabled is True
    assert env_2fa.user.totp_secret == "CURRENT-SECRET"


def test_setup_2fa_with_valid_code_reissues_secret(env_2fa):
    token = _access_for(env_2fa.user)
    env_2fa.session.script(env_2fa.user)

    response = env_2fa.client.post(
        f"{API}/auth/2fa/setup", json={"totp": "123456"}, headers=env_2fa.bearer(token)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["secret"] and body["secret"] != "CURRENT-SECRET"
    assert env_2fa.user.totp_secret == body["secret"]
    assert env_2fa.user.totp_enabled is False


def test_setup_2fa_without_enabled_2fa_still_works(env):
    token = _access_for(env.user)
    env.session.script(env.user)

    response = env.client.post(f"{API}/auth/2fa/setup", headers=env.bearer(token))

    assert response.status_code == 200
    assert env.user.totp_secret == response.json()["secret"]
    assert env.user.totp_enabled is False


# ── Unit: services/refresh_tokens ────────────────────────────────────────


def _payload(*, jti="abc123", ver=0, ttl=600):
    now = int(time.time())
    data = {"sub": "u", "type": "refresh", "iat": now, "exp": now + ttl, "ver": ver}
    if jti:
        data["jti"] = jti
    return data


def test_claim_is_single_use():
    redis = _FakeRedis()
    payload = _payload()

    assert _run(refresh_tokens.claim(redis, token="t", payload=payload)) is (
        refresh_tokens.ClaimResult.first
    )
    assert _run(refresh_tokens.claim(redis, token="t", payload=payload)) is (
        refresh_tokens.ClaimResult.reused
    )
    assert redis.store["auth:refresh:revoked:abc123"] == refresh_tokens.REVOKED_ROTATED


def test_claim_after_logout_is_not_reuse():
    redis = _FakeRedis()
    payload = _payload()
    _run(refresh_tokens.revoke(redis, token="t", payload=payload))

    assert _run(refresh_tokens.claim(redis, token="t", payload=payload)) is (
        refresh_tokens.ClaimResult.logged_out
    )
    assert "auth:refresh:epoch:u" not in redis.store


def test_claim_fail_open_when_redis_down():
    assert _run(
        refresh_tokens.claim(_BrokenRedis(), token="t", payload=_payload())
    ) is refresh_tokens.ClaimResult.unknown


def test_epoch_outdated_semantics():
    assert refresh_tokens.epoch_outdated({"ver": 0}, 0) is False
    assert refresh_tokens.epoch_outdated({}, 0) is False  # легаси = нулевая эпоха
    assert refresh_tokens.epoch_outdated({"ver": 0}, 2) is True
    assert refresh_tokens.epoch_outdated({"ver": 2}, 2) is False
    assert refresh_tokens.epoch_outdated({"ver": 0}, None) is False  # fail-open


def test_revoked_entry_ttl_matches_token_lifetime():
    redis = _FakeRedis()
    payload = _payload(ttl=600)

    _run(refresh_tokens.claim(redis, token="t", payload=payload))

    ttl = redis.expires["auth:refresh:revoked:abc123"]
    assert 590 <= ttl <= 600


# ── must_change_password: флаг в login/refresh и его сброс ───────────────


def test_login_returns_must_change_password_flag(env):
    env.user.must_change_password = True
    env.session.script(env.user, env.tenant)

    pair = env.login().json()

    assert pair["must_change_password"] is True


def test_login_returns_false_when_flag_cleared(env):
    env.user.must_change_password = False
    env.session.script(env.user, env.tenant)

    assert env.login().json()["must_change_password"] is False


def test_refresh_returns_current_must_change_password_flag(env):
    env.user.must_change_password = True
    env.session.script(env.user, env.tenant)
    first = env.login().json()
    assert first["must_change_password"] is True

    env.user.must_change_password = False
    env.session.script(env.user, env.tenant)
    pair = env.refresh().json()

    assert pair["must_change_password"] is False


def test_change_password_clears_must_change_password(env):
    env.user.must_change_password = True
    token = _access_for(env.user)
    env.session.script(env.user)

    response = env.client.post(
        f"{API}/auth/change-password",
        json={"current_password": "secret", "new_password": "new-password-1"},
        headers=env.bearer(token),
    )

    assert response.status_code == 204
    assert env.user.must_change_password is False


# ── Access-токены и эпоха пользователя ──────────────────────────────────


def _access_for_epoch(user, epoch: int) -> str:
    return create_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role.value,
        token_type="access",
        refresh_epoch=epoch,
    )


def _legacy_access(user) -> str:
    """Access в формате до эпох: без `ver` (и без `jti`)."""
    now = int(time.time())
    payload = {
        "sub": str(user.id),
        "tenant_id": str(user.tenant_id),
        "role": "tenant_admin",
        "type": "access",
        "iat": now,
        "exp": now + 900,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def _change_password(env, token: str):
    return env.client.post(
        f"{API}/auth/change-password",
        json={"current_password": "secret", "new_password": "new-password-1"},
        headers=env.bearer(token),
    )


def test_access_token_carries_jti_and_current_epoch(env):
    data = decode_token(_access_for(env.user), expected_type="access")
    assert data["jti"]
    assert data["ver"] == 0


def test_access_token_with_current_epoch_passes(env):
    env.redis.store[f"auth:refresh:epoch:{env.user.id}"] = "2"
    token = _access_for_epoch(env.user, 2)
    env.session.script(env.user)

    assert _change_password(env, token).status_code == 204


def test_access_token_dies_immediately_after_epoch_bump(env):
    token = _access_for(env.user)
    env.redis.store[f"auth:refresh:epoch:{env.user.id}"] = "1"
    env.session.script(env.user)

    response = _change_password(env, token)

    assert response.status_code == 401
    assert response.json()["detail"] == "Token revoked"
    assert env.session.commits == 0, "пароль не должен меняться по погашенному токену"


def test_access_token_fail_open_when_redis_down(env):
    env.app.dependency_overrides[get_redis] = lambda: _BrokenRedis()
    token = _access_for(env.user)
    env.session.script(env.user)

    assert _change_password(env, token).status_code == 204


def test_legacy_access_without_ver_is_epoch_zero(env):
    token = _legacy_access(env.user)
    env.session.script(env.user)

    assert _change_password(env, token).status_code == 204


def test_legacy_access_without_ver_dies_after_revocation(env):
    token = _legacy_access(env.user)
    env.redis.store[f"auth:refresh:epoch:{env.user.id}"] = "1"
    env.session.script(env.user)

    response = _change_password(env, token)

    assert response.status_code == 401
    assert response.json()["detail"] == "Token revoked"
