"""REST API: управление учётными записями пользователей админ-консоли.

Скоп доступа:
- viewer/operator   — могут только посмотреть собственный профиль (через /me),
                      сюда не приходят.
- tenant_admin      — CRUD пользователей внутри своего тенанта.
                      Не может выдать роль выше своей (т.е. superadmin).
- superadmin        — то же по всем тенантам. Может передать `tenant_id`
                      в payload `POST /users`, чтобы создать пользователя
                      в произвольном тенанте (нужен при онбординге УК).

Защиты от self-lockout:
- нельзя понизить или отключить себя;
- нельзя удалить последнего активного superadmin.

Пароли:
- при создании сервер генерирует временный пароль и возвращает ОДИН РАЗ
  в ответе POST /users. Передайте пользователю любым защищённым каналом —
  он сменит на свой через /settings/security.
- /reset-password работает так же: генерируется новый, возвращается один раз.
"""

from __future__ import annotations

import secrets
import string
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import (
    Principal,
    PrincipalDep,
    RedisDep,
    SessionDep,
    TenantAdminDep,
    _ROLE_RANK,
)
from app.db.models.core import Tenant, User, UserRole
from app.services import refresh_tokens
from app.services.audit_service import write_audit

router = APIRouter(prefix="/users", tags=["users"])


# ─── Schemas ──────────────────────────────────────────────────────────────


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    role: UserRole
    is_active: bool
    totp_enabled: bool
    last_login_at: datetime | None
    created_at: datetime
    tenant_id: uuid.UUID

    model_config = {"from_attributes": True}


class UserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    role: UserRole
    # Только для superadmin: создание пользователя в другом тенанте.
    # tenant_admin это поле игнорируется (юзер создаётся в actor.tenant_id).
    tenant_id: uuid.UUID | None = None


class UserUpdate(BaseModel):
    role: UserRole | None = None
    is_active: bool | None = None


class CreatedUser(BaseModel):
    user: UserOut
    temporary_password: str


class PasswordReset(BaseModel):
    user_id: uuid.UUID
    temporary_password: str


# ─── Helpers ──────────────────────────────────────────────────────────────


_ALLOWED_PWD_CHARS = string.ascii_letters + string.digits + "-_!?"


def _gen_password(length: int = 18) -> str:
    return "".join(secrets.choice(_ALLOWED_PWD_CHARS) for _ in range(length))


def _ensure_can_assign_role(actor: Principal, target_role: UserRole) -> None:
    """tenant_admin не может выдать роль выше своей; superadmin может всё."""
    if _ROLE_RANK[target_role] > _ROLE_RANK[actor.role]:
        raise HTTPException(
            status_code=403,
            detail=f"Нельзя присвоить роль {target_role.value}: ваша роль {actor.role.value}",
        )


async def _load_target(
    session: AsyncSession, actor: Principal, user_id: uuid.UUID,
) -> User:
    u = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if u is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    # tenant_admin видит только своего тенанта
    if actor.role != UserRole.superadmin and u.tenant_id != actor.tenant_id:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return u


async def _count_active_superadmins(session: AsyncSession) -> int:
    return (await session.execute(
        select(func.count()).select_from(User).where(
            User.role == UserRole.superadmin, User.is_active.is_(True),
        )
    )).scalar_one()


# ─── Endpoints ────────────────────────────────────────────────────────────


@router.get("", response_model=list[UserOut])
async def list_users(actor: TenantAdminDep, session: SessionDep):
    """Список пользователей: tenant_admin видит своего тенанта, superadmin — всех."""
    q = select(User).order_by(User.created_at.asc())
    if actor.role != UserRole.superadmin:
        q = q.where(User.tenant_id == actor.tenant_id)
    rows = (await session.execute(q)).scalars().all()
    return rows


@router.post("", response_model=CreatedUser, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate,
    actor: TenantAdminDep,
    session: SessionDep,
):
    _ensure_can_assign_role(actor, payload.role)
    email = payload.email.strip().lower()
    if "@" not in email or "." not in email.split("@", 1)[1]:
        raise HTTPException(status_code=400, detail="Похоже, это не email")

    # Целевой тенант: superadmin может явно указать, остальные — только свой
    target_tenant_id = actor.tenant_id
    if payload.tenant_id is not None and payload.tenant_id != actor.tenant_id:
        if actor.role != UserRole.superadmin:
            raise HTTPException(
                status_code=403,
                detail="Только superadmin может создавать пользователей в чужом тенанте",
            )
        tenant_row = (await session.execute(
            select(Tenant).where(Tenant.id == payload.tenant_id)
        )).scalar_one_or_none()
        if tenant_row is None:
            raise HTTPException(status_code=404, detail="Тенант не найден")
        target_tenant_id = payload.tenant_id

    # Email должен быть уникален глобально, а не в пределах тенанта: вход идёт
    # по одному email без выбора кабинета, поэтому дубль ломает вход в обоих.
    from app.services.auth import find_email_owner, hash_password

    owner = await find_email_owner(session, email)
    if owner is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "Пользователь с таким email уже существует в тенанте"
                if owner[0] == target_tenant_id
                else f"Email уже занят в кабинете «{owner[1]}». Вход в консоль общий "
                     f"для всех кабинетов, поэтому адрес должен быть уникальным."
            ),
        )

    pwd = _gen_password()
    user = User(
        tenant_id=target_tenant_id,
        email=email,
        password_hash=hash_password(pwd),
        role=payload.role,
        is_active=True,
        must_change_password=True,
    )
    session.add(user)
    await session.flush()
    audit_payload = {"email": email, "role": payload.role.value}
    if target_tenant_id != actor.tenant_id:
        audit_payload["cross_tenant"] = True
    await write_audit(
        session, tenant_id=target_tenant_id, actor_user_id=actor.user_id,
        action="user.create", target_type="user", target_id=str(user.id),
        payload=audit_payload,
    )
    await session.commit()
    await session.refresh(user)
    return CreatedUser(user=UserOut.model_validate(user), temporary_password=pwd)


@router.put("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: uuid.UUID,
    payload: UserUpdate,
    actor: TenantAdminDep,
    session: SessionDep,
    redis: RedisDep,
):
    target = await _load_target(session, actor, user_id)
    was_active = target.is_active

    # Защита от self-lockout
    if target.id == actor.user_id and payload.is_active is False:
        raise HTTPException(status_code=400, detail="Нельзя отключить самого себя")
    if target.id == actor.user_id and payload.role is not None and payload.role != target.role:
        raise HTTPException(status_code=400, detail="Нельзя изменить собственную роль")

    # diff считается ДО присваивания: иначе сравнение «старое vs новое»
    # всегда ложно и изменение не попадает в audit_log.
    diff: dict = {}

    if payload.role is not None:
        _ensure_can_assign_role(actor, payload.role)
        # И запрет понизить чужого superadmin'а, если ты сам не superadmin
        if target.role == UserRole.superadmin and actor.role != UserRole.superadmin:
            raise HTTPException(status_code=403, detail="Только superadmin может менять роль другого superadmin")
        # Если понижаем последнего активного superadmin'а — нельзя
        if target.role == UserRole.superadmin and payload.role != UserRole.superadmin and target.is_active:
            n = await _count_active_superadmins(session)
            if n <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Нельзя оставить систему без superadmin. Сначала назначьте другого.",
                )
        if target.role != payload.role:
            diff["role"] = {"old": target.role.value, "new": payload.role.value}
        target.role = payload.role

    if payload.is_active is not None:
        if target.role == UserRole.superadmin and actor.role != UserRole.superadmin:
            raise HTTPException(status_code=403, detail="Только superadmin может включать/отключать другого superadmin")
        if not payload.is_active and target.role == UserRole.superadmin and target.is_active:
            n = await _count_active_superadmins(session)
            if n <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Нельзя отключить последнего активного superadmin",
                )
        if target.is_active != payload.is_active:
            diff["is_active"] = {"old": target.is_active, "new": payload.is_active}
        target.is_active = payload.is_active

    if diff:
        audit_payload: dict = {"email": target.email, "changes": diff}
        if target.tenant_id != actor.tenant_id:
            audit_payload["cross_tenant"] = True
        await write_audit(
            session, tenant_id=target.tenant_id, actor_user_id=actor.user_id,
            action="user.update", target_type="user", target_id=str(target.id),
            payload=audit_payload,
        )
    await session.commit()
    if was_active and not target.is_active:
        # Деактивация: все выданные refresh гасим (access истечёт сам).
        await refresh_tokens.revoke_all_for_user(redis, target.id)
    await session.refresh(target)
    return UserOut.model_validate(target)


@router.post("/{user_id}/reset-password", response_model=PasswordReset)
async def reset_password(
    user_id: uuid.UUID,
    actor: TenantAdminDep,
    session: SessionDep,
    redis: RedisDep,
):
    target = await _load_target(session, actor, user_id)
    # tenant_admin не может ресетить superadmin'у пароль
    if target.role == UserRole.superadmin and actor.role != UserRole.superadmin:
        raise HTTPException(status_code=403, detail="Только superadmin может сбросить пароль superadmin")
    from app.services.auth import hash_password
    pwd = _gen_password()
    # Состояние до мутации: после сброса totp_enabled уже False.
    totp_was_enabled = target.totp_enabled
    target.password_hash = hash_password(pwd)
    target.totp_enabled = False
    target.totp_secret = None
    target.must_change_password = True
    audit_payload: dict = {"email": target.email, "totp_was_enabled": totp_was_enabled}
    # Cross-tenant операцию пишем в лог тенанта цели, не актора.
    if target.tenant_id != actor.tenant_id:
        audit_payload["cross_tenant"] = True
    await write_audit(
        session, tenant_id=target.tenant_id, actor_user_id=actor.user_id,
        action="user.reset_password", target_type="user", target_id=str(target.id),
        payload=audit_payload,
    )
    await session.commit()
    # Сброс пароля администратором — все прежние сессии пользователя недействительны.
    await refresh_tokens.revoke_all_for_user(redis, target.id)
    return PasswordReset(user_id=target.id, temporary_password=pwd)
