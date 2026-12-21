"""Тесты аудита управления пользователями (users.py).

Проверяем аудит пользователей и смену ролей:
- смена роли пишет `user.update` со старым и новым значением (раньше diff
  строился после присваивания и всегда был пуст);
- смена is_active по-прежнему аудируется;
- cross-tenant действие superadmin'а пишется в тенант цели, не актора;
- reset_password пишет tenant цели и фактическое прежнее состояние TOTP;
- create_user по-прежнему пишет в тенант цели.

Без реальной БД: фейковая сессия собирает `session.add`, запросы различаются
по скомпилированному SQL. Асинхронные кейсы — через asyncio.run (pytest-asyncio
в зависимостях нет, как и в остальных тестах бэкенда).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.api.v1.deps import Principal  # noqa: E402
from app.api.v1.users import (  # noqa: E402
    UserCreate,
    UserUpdate,
    create_user,
    reset_password,
    update_user,
)
from app.db.models.core import AuditLog, User, UserRole  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _Result:
    def __init__(self, *, one=None, count=None, first=None):
        self._one = one
        self._count = count
        self._first = first

    def scalar_one_or_none(self):
        return self._one

    def scalar_one(self):
        return self._count

    def first(self):
        return self._first


class _FakeSession:
    def __init__(self, *, user=None, tenant=None, superadmin_count=2, email_owner=None):
        self._user = user
        self._tenant = tenant
        self._superadmin_count = superadmin_count
        self._email_owner = email_owner
        self.added: list = []
        self.commits = 0

    async def execute(self, stmt):
        sql = str(stmt).lower()
        if "count(" in sql:
            return _Result(count=self._superadmin_count)
        if "tenants.slug" in sql and " join " in sql:
            return _Result(first=self._email_owner)
        if "from tenants" in sql:
            return _Result(one=self._tenant)
        if "from users" in sql:
            return _Result(one=self._user)
        raise AssertionError(f"непредвиденный запрос: {sql}")

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        # Эмулируем python-side default id, который применяется при INSERT.
        for obj in self.added:
            if getattr(obj, "id", "missing") is None:
                obj.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        # Эмулируем server_default/default колонок после INSERT.
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)
        if getattr(obj, "totp_enabled", None) is None:
            obj.totp_enabled = False


def _make_user(
    *,
    tenant_id: uuid.UUID | None = None,
    role: UserRole = UserRole.operator,
    is_active: bool = True,
    totp_enabled: bool = False,
    totp_secret: str | None = None,
    must_change_password: bool = False,
) -> User:
    return User(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        email="target@example.com",
        password_hash="hash",
        role=role,
        is_active=is_active,
        totp_enabled=totp_enabled,
        totp_secret=totp_secret,
        must_change_password=must_change_password,
        last_login_at=None,
        created_at=datetime.now(timezone.utc),
    )


def _audits(session: _FakeSession) -> list[AuditLog]:
    return [o for o in session.added if isinstance(o, AuditLog)]


def _run(coro):
    return asyncio.run(coro)


# ── update_user ──────────────────────────────────────────────────────────


def test_role_change_writes_audit_with_old_and_new():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _run(update_user(target.id, UserUpdate(role=UserRole.viewer), actor, session, None))

    assert target.role is UserRole.viewer
    [entry] = _audits(session)
    assert entry.action == "user.update"
    assert entry.tenant_id == tenant_id
    assert entry.target_id == str(target.id)
    assert entry.payload["changes"]["role"] == {"old": "operator", "new": "viewer"}
    assert "cross_tenant" not in entry.payload
    assert session.commits == 1


def test_is_active_change_still_audited():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _run(update_user(target.id, UserUpdate(is_active=False), actor, session, None))

    assert target.is_active is False
    [entry] = _audits(session)
    assert entry.payload["changes"] == {"is_active": {"old": True, "new": False}}


def test_role_and_is_active_change_in_one_update():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _run(update_user(
        target.id, UserUpdate(role=UserRole.viewer, is_active=False), actor, session, None,
    ))

    [entry] = _audits(session)
    assert entry.payload["changes"] == {
        "role": {"old": "operator", "new": "viewer"},
        "is_active": {"old": True, "new": False},
    }


def test_cross_tenant_update_audited_in_target_tenant():
    actor_tenant, target_tenant = uuid.uuid4(), uuid.uuid4()
    target = _make_user(tenant_id=target_tenant, role=UserRole.viewer)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=actor_tenant, role=UserRole.superadmin)
    session = _FakeSession(user=target)

    _run(update_user(target.id, UserUpdate(role=UserRole.operator), actor, session, None))

    [entry] = _audits(session)
    assert entry.tenant_id == target_tenant
    assert entry.tenant_id != actor_tenant
    assert entry.payload["cross_tenant"] is True


def test_no_op_update_writes_no_audit():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _run(update_user(target.id, UserUpdate(role=UserRole.operator), actor, session, None))

    assert _audits(session) == []
    assert session.commits == 1


# ── reset_password ───────────────────────────────────────────────────────


def test_reset_password_cross_tenant_audited_in_target_tenant():
    actor_tenant, target_tenant = uuid.uuid4(), uuid.uuid4()
    target = _make_user(tenant_id=target_tenant, role=UserRole.viewer, totp_enabled=True)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=actor_tenant, role=UserRole.superadmin)
    session = _FakeSession(user=target)

    out = _run(reset_password(target.id, actor, session, None))

    assert out.temporary_password
    assert target.totp_enabled is False
    [entry] = _audits(session)
    assert entry.tenant_id == target_tenant
    assert entry.payload["totp_was_enabled"] is True
    assert entry.payload["cross_tenant"] is True


def test_reset_password_records_totp_was_disabled():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator, totp_enabled=False)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _run(reset_password(target.id, actor, session, None))

    [entry] = _audits(session)
    assert entry.payload["totp_was_enabled"] is False
    assert "cross_tenant" not in entry.payload


# ── create_user ──────────────────────────────────────────────────────────


def test_create_user_in_foreign_tenant_audited_in_target_tenant():
    actor_tenant, target_tenant = uuid.uuid4(), uuid.uuid4()
    actor = Principal(user_id=uuid.uuid4(), tenant_id=actor_tenant, role=UserRole.superadmin)
    session = _FakeSession(
        tenant=SimpleNamespace(id=target_tenant, slug="other"),
        email_owner=None,
    )

    out = _run(create_user(
        UserCreate(
            email="new@example.com",
            role=UserRole.viewer,
            tenant_id=target_tenant,
        ),
        actor,
        session,
    ))

    assert out.user.tenant_id == target_tenant
    [entry] = _audits(session)
    assert entry.action == "user.create"
    assert entry.tenant_id == target_tenant
    assert entry.payload["cross_tenant"] is True


# ── must_change_password / очистка TOTP ──────────────────────────────────


def test_reset_password_clears_totp_secret_and_sets_flag():
    tenant_id = uuid.uuid4()
    target = _make_user(
        tenant_id=tenant_id,
        role=UserRole.operator,
        totp_enabled=True,
        totp_secret="JBSWY3DPEHPK3PXP",
        must_change_password=False,
    )
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    out = _run(reset_password(target.id, actor, session, None))

    assert out.temporary_password
    assert target.totp_enabled is False
    assert target.totp_secret is None
    assert target.must_change_password is True


def test_create_user_requires_password_change():
    tenant_id = uuid.uuid4()
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(email_owner=None)

    out = _run(create_user(
        UserCreate(email="new@example.com", role=UserRole.viewer),
        actor,
        session,
    ))

    created = next(o for o in session.added if isinstance(o, User))
    assert created.must_change_password is True
    assert out.user.id == created.id
