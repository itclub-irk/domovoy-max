"""Тесты защиты от эскалации ролей (RBAC).

Покрываем:
- tenant_admin не может создать пользователя с ролью superadmin;
- tenant_admin не может повысить кого-либо до superadmin;
- tenant_admin не может понизить/изменить чужого superadmin'а;
- tenant_admin не видит superadmin'а другого тенанта (404, не 403);
- нельзя изменить собственную роль;
- require_role отсекает роль ниже минимальной;
- superadmin может назначать superadmin;
- онбординг тенанта не даёт создать superadmin (валидатор схемы).

Без реальной БД: фейковая сессия, как в test_users_audit.py. Асинхронные
кейсы — через asyncio.run (pytest-asyncio в зависимостях нет).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.api.v1.deps import Principal, require_role  # noqa: E402
from app.api.v1.tenants import CreateAdminInline, TenantCreate  # noqa: E402
from app.api.v1.users import (  # noqa: E402
    UserCreate,
    UserUpdate,
    _ensure_can_assign_role,
    create_user,
    update_user,
)
from app.db.models.core import User, UserRole  # noqa: E402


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
        for obj in self.added:
            if getattr(obj, "id", "missing") is None:
                obj.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)
        if getattr(obj, "totp_enabled", None) is None:
            obj.totp_enabled = False


def _make_user(
    *,
    tenant_id: uuid.UUID | None = None,
    role: UserRole = UserRole.operator,
    is_active: bool = True,
) -> User:
    return User(
        id=uuid.uuid4(),
        tenant_id=tenant_id or uuid.uuid4(),
        email="target@example.com",
        password_hash="hash",
        role=role,
        is_active=is_active,
        totp_enabled=False,
        totp_secret=None,
        must_change_password=False,
        last_login_at=None,
        created_at=datetime.now(timezone.utc),
    )


def _run(coro):
    return asyncio.run(coro)


def _forbidden(coro) -> HTTPException:
    with pytest.raises(HTTPException) as exc:
        _run(coro)
    assert exc.value.status_code == 403
    return exc.value


# ── create_user: назначение роли ─────────────────────────────────────────


def test_tenant_admin_cannot_create_superadmin():
    actor = Principal(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.tenant_admin,
    )
    session = _FakeSession()

    _forbidden(create_user(
        UserCreate(email="new@example.com", role=UserRole.superadmin),
        actor,
        session,
    ))

    assert session.added == []
    assert session.commits == 0


def test_tenant_admin_can_create_peer_tenant_admin():
    tenant_id = uuid.uuid4()
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(email_owner=None)

    _run(create_user(
        UserCreate(email="peer@example.com", role=UserRole.tenant_admin),
        actor,
        session,
    ))

    created = next(o for o in session.added if isinstance(o, User))
    assert created.role is UserRole.tenant_admin
    assert created.tenant_id == tenant_id


def test_superadmin_can_create_superadmin():
    actor = Principal(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.superadmin,
    )
    session = _FakeSession(email_owner=None)

    _run(create_user(
        UserCreate(email="root2@example.com", role=UserRole.superadmin),
        actor,
        session,
    ))

    created = next(o for o in session.added if isinstance(o, User))
    assert created.role is UserRole.superadmin


# ── update_user: повышение и чужой superadmin ────────────────────────────


def test_tenant_admin_cannot_promote_to_superadmin():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _forbidden(update_user(
        target.id, UserUpdate(role=UserRole.superadmin), actor, session, None,
    ))

    assert target.role is UserRole.operator
    assert session.commits == 0


def test_tenant_admin_cannot_change_foreign_superadmin_role():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.superadmin)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    _forbidden(update_user(
        target.id, UserUpdate(role=UserRole.viewer), actor, session, None,
    ))

    assert target.role is UserRole.superadmin
    assert session.commits == 0


def test_tenant_admin_cannot_deactivate_superadmin():
    """tenant_admin не может отключить учётку superadmin'а (403).

    Гвард добавлен 2026-12-08 после находки характеризационным тестом:
    раньше `update_user` запрещал менять роль superadmin'а, но пропускал
    `is_active=False` при >=2 активных superadmin'ах.
    """
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.superadmin)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target, superadmin_count=2)

    with pytest.raises(HTTPException) as exc:
        _run(update_user(
            target.id, UserUpdate(is_active=False), actor, session, None,
        ))

    assert exc.value.status_code == 403
    assert target.is_active is True


def test_tenant_admin_does_not_see_superadmin_of_other_tenant():
    target = _make_user(tenant_id=uuid.uuid4(), role=UserRole.superadmin)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    with pytest.raises(HTTPException) as exc:
        _run(update_user(
            target.id, UserUpdate(role=UserRole.viewer), actor, session, None,
        ))
    assert exc.value.status_code == 404


def test_cannot_change_own_role():
    tenant_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.tenant_admin)
    target.id = actor_id
    actor = Principal(user_id=actor_id, tenant_id=tenant_id, role=UserRole.tenant_admin)
    session = _FakeSession(user=target)

    with pytest.raises(HTTPException) as exc:
        _run(update_user(
            target.id, UserUpdate(role=UserRole.superadmin), actor, session, None,
        ))
    assert exc.value.status_code == 400


def test_superadmin_can_promote_operator_to_superadmin():
    tenant_id = uuid.uuid4()
    target = _make_user(tenant_id=tenant_id, role=UserRole.operator)
    actor = Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=UserRole.superadmin)
    session = _FakeSession(user=target)

    _run(update_user(
        target.id, UserUpdate(role=UserRole.superadmin), actor, session, None,
    ))

    assert target.role is UserRole.superadmin


# ── require_role / _ensure_can_assign_role ───────────────────────────────


def test_require_role_rejects_operator_for_tenant_admin():
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.operator,
    )
    check = require_role(UserRole.tenant_admin)

    with pytest.raises(HTTPException) as exc:
        _run(check(principal))
    assert exc.value.status_code == 403


def test_require_role_rejects_tenant_admin_for_superadmin():
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.tenant_admin,
    )
    check = require_role(UserRole.superadmin)

    with pytest.raises(HTTPException) as exc:
        _run(check(principal))
    assert exc.value.status_code == 403


def test_require_role_accepts_superadmin():
    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), role=UserRole.superadmin,
    )
    check = require_role(UserRole.superadmin)

    assert _run(check(principal)) is principal


def test_ensure_can_assign_role_matrix():
    tenant_id = uuid.uuid4()

    def actor(role: UserRole) -> Principal:
        return Principal(user_id=uuid.uuid4(), tenant_id=tenant_id, role=role)

    _ensure_can_assign_role(actor(UserRole.viewer), UserRole.viewer)
    _ensure_can_assign_role(actor(UserRole.operator), UserRole.viewer)
    _ensure_can_assign_role(actor(UserRole.tenant_admin), UserRole.tenant_admin)
    _ensure_can_assign_role(actor(UserRole.superadmin), UserRole.superadmin)

    for role in (UserRole.operator, UserRole.tenant_admin, UserRole.superadmin):
        with pytest.raises(HTTPException) as exc:
            _ensure_can_assign_role(actor(UserRole.viewer), role)
        assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:
        _ensure_can_assign_role(actor(UserRole.tenant_admin), UserRole.superadmin)
    assert exc.value.status_code == 403


# ── Онбординг тенанта: superadmin через схему не проходит ────────────────


def test_create_admin_inline_rejects_superadmin():
    with pytest.raises(ValidationError):
        CreateAdminInline(email="admin@example.com", role=UserRole.superadmin)


def test_tenant_create_rejects_nested_superadmin_admin():
    with pytest.raises(ValidationError):
        TenantCreate(
            slug="new-uk",
            name="Новая УК",
            create_admin={"email": "admin@example.com", "role": "superadmin"},
        )


def test_tenant_create_accepts_tenant_admin_admin():
    payload = TenantCreate(
        slug="new-uk",
        name="Новая УК",
        create_admin={"email": "admin@example.com", "role": "tenant_admin"},
    )
    assert payload.create_admin is not None
    assert payload.create_admin.role is UserRole.tenant_admin
