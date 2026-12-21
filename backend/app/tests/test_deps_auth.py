"""Тесты зависимостей авторизации (deps.py).

Проверяем статический X-Admin-Token и его аудит:
- допустимые токены берутся из ADMIN_API_TOKENS (несколько через запятую);
- `ADMIN_API_TOKEN` работает как fallback с deprecation-warning;
- сравнение — `hmac.compare_digest` (защита от timing-атак);
- каждый успешный вызов пишется в audit_log (`admin_token.call`: метод,
  путь, IP, фингерпринт, источник);
- неверный токен → 401 и НЕ пишет аудит (нет write-amplification для сканеров);
- ничего не настроено → 503;
- ошибка аудита не блокирует системный вызов;
- отсутствующий tenant в `get_current_tenant` → 404 (было 500 при admin-token);
- найденный tenant возвращается как есть.

Без реальной БД: сессия — фейк, отдающий заранее заданный результат на execute;
audit-сессия подменяется в памяти.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app.api.v1 import deps  # noqa: E402
from app.config import settings  # noqa: E402
from app.db.models.core import AuditLog, UserRole  # noqa: E402


class _Result:
    def __init__(self, item):
        self._item = item

    def scalar_one_or_none(self):
        return self._item


class _Session:
    def __init__(self, item):
        self._item = item
        self.queries = 0

    async def execute(self, stmt):
        self.queries += 1
        return _Result(self._item)


def _request(
    method: str = "POST",
    path: str = "/api/v1/tenants",
    client: tuple[str, int] | None = ("10.77.0.5", 44321),
) -> Request:
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "client": client,
        "server": ("testserver", 443),
        "root_path": "",
    }
    return Request(scope)


class _FakeAuditSession:
    """Подмена AsyncSessionLocal для audit_service: копит AuditLog-объекты."""

    def __init__(self):
        self.added: list = []
        self.committed = False

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def admin_tokens(monkeypatch):
    """ADMIN_API_TOKENS = два токена; legacy не задан."""
    monkeypatch.setattr(settings, "admin_api_tokens", "system-token, second-token")
    monkeypatch.setattr(settings, "admin_api_token", "")


@pytest.fixture
def audit(monkeypatch):
    """Перехват audit-записи: возвращает fake-сессию, куда пишет audit_service."""
    from app.services import audit_service

    fake = _FakeAuditSession()
    monkeypatch.setattr(audit_service, "AsyncSessionLocal", lambda: fake)
    return fake


def test_admin_token_uses_constant_time_compare(monkeypatch, admin_tokens, audit):
    tenant = type("T", (), {"id": uuid.uuid4()})()
    calls: list[tuple[str, str]] = []
    real = deps.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(deps.hmac, "compare_digest", spy)

    principal = _run(
        deps.get_principal(
            request=_request(),
            session=_Session(tenant),
            redis=None,
            x_admin_token="system-token",
        )
    )

    assert principal.is_admin_token is True
    assert principal.role is UserRole.superadmin
    assert principal.tenant_id == tenant.id
    # Сравнение идёт со всеми настроенными токенами (без раннего выхода).
    assert ("system-token", "system-token") in calls
    assert ("system-token", "second-token") in calls


def test_admin_token_call_is_audited(admin_tokens, audit):
    tenant = type("T", (), {"id": uuid.uuid4()})()

    _run(
        deps.get_principal(
            request=_request("GET", "/api/v1/tenants"),
            session=_Session(tenant),
            redis=None,
            x_admin_token="second-token",
        )
    )

    assert audit.committed is True
    assert len(audit.added) == 1
    row = audit.added[0]
    assert isinstance(row, AuditLog)
    assert row.action == "admin_token.call"
    assert row.tenant_id is None  # системное действие без user-context
    assert row.actor_user_id is None
    assert row.target_type == "endpoint"
    assert row.target_id == "GET /api/v1/tenants"
    assert row.ip == "10.77.0.5"
    assert row.payload["method"] == "GET"
    assert row.payload["path"] == "/api/v1/tenants"
    assert row.payload["source"] == "env"
    assert row.payload["token_fp"] == deps._token_fingerprint("second-token")


def test_second_configured_token_is_accepted(admin_tokens, audit):
    tenant = type("T", (), {"id": uuid.uuid4()})()

    principal = _run(
        deps.get_principal(
            request=_request(),
            session=_Session(tenant),
            redis=None,
            x_admin_token="second-token",
        )
    )

    assert principal.is_admin_token is True


def test_revoked_token_is_401_without_audit(monkeypatch, admin_tokens, audit):
    # Ротация: убрали второй токен из env (без редеплоя кода).
    monkeypatch.setattr(settings, "admin_api_tokens", "system-token")

    with pytest.raises(HTTPException) as exc:
        _run(
            deps.get_principal(
                request=_request(),
                session=_Session(None),
                redis=None,
                x_admin_token="second-token",
            )
        )

    assert exc.value.status_code == 401
    assert audit.added == [], "отказ не аудируется (write-amplification)"


def test_invalid_admin_token_is_401(admin_tokens, audit):
    with pytest.raises(HTTPException) as exc:
        _run(
            deps.get_principal(
                request=_request(),
                session=_Session(None),
                redis=None,
                x_admin_token="wrong",
            )
        )

    assert exc.value.status_code == 401
    assert audit.added == []


def test_legacy_admin_token_fallback_warns(monkeypatch, audit):
    monkeypatch.setattr(settings, "admin_api_tokens", "")
    monkeypatch.setattr(settings, "admin_api_token", "old-token")
    warnings: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        deps.log, "warning", lambda event, **kw: warnings.append((event, kw))
    )
    tenant = type("T", (), {"id": uuid.uuid4()})()

    principal = _run(
        deps.get_principal(
            request=_request(),
            session=_Session(tenant),
            redis=None,
            x_admin_token="old-token",
        )
    )

    assert principal.is_admin_token is True
    assert ("admin_token.deprecated_fallback_used", ) == tuple(w[0] for w in warnings)
    assert audit.added[0].payload["source"] == "legacy"


def test_admin_token_not_configured_is_503(monkeypatch, audit):
    monkeypatch.setattr(settings, "admin_api_tokens", "")
    monkeypatch.setattr(settings, "admin_api_token", "")

    with pytest.raises(HTTPException) as exc:
        _run(
            deps.get_principal(
                request=_request(),
                session=_Session(None),
                redis=None,
                x_admin_token="anything",
            )
        )

    assert exc.value.status_code == 503
    assert audit.added == []


def test_audit_failure_does_not_block_call(monkeypatch, admin_tokens):
    from app.services import audit_service

    class _Broken:
        def add(self, obj):
            raise RuntimeError("audit db down")

        async def commit(self):
            raise RuntimeError("audit db down")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(audit_service, "AsyncSessionLocal", lambda: _Broken())
    errors: list[str] = []
    monkeypatch.setattr(deps.log, "error", lambda event, **kw: errors.append(event))
    tenant = type("T", (), {"id": uuid.uuid4()})()

    principal = _run(
        deps.get_principal(
            request=_request(),
            session=_Session(tenant),
            redis=None,
            x_admin_token="system-token",
        )
    )

    assert principal.is_admin_token is True
    assert "admin_token.audit_failed" in errors


def test_get_current_tenant_missing_returns_404():
    principal = deps.Principal(
        user_id=None, tenant_id=uuid.uuid4(), role=UserRole.superadmin, is_admin_token=True
    )

    with pytest.raises(HTTPException) as exc:
        _run(deps.get_current_tenant(p=principal, session=_Session(None)))

    assert exc.value.status_code == 404
    assert exc.value.detail == "Tenant not found"


def test_get_current_tenant_returns_tenant():
    tenant = type("T", (), {"id": uuid.uuid4(), "slug": "demo"})()
    principal = deps.Principal(
        user_id=None, tenant_id=tenant.id, role=UserRole.superadmin, is_admin_token=True
    )

    out = _run(deps.get_current_tenant(p=principal, session=_Session(tenant)))

    assert out is tenant
