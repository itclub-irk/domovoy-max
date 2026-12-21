"""REST API: управление тенантами (УК).

Только для superadmin. Используется при подключении новой УК:
- создание тенанта (slug/name/timezone/description)
- опциональный сидинг дефолтной конфигурации (модерация + экстренные)
- опциональное создание первого `tenant_admin` УК с временным паролем
  (показывается ОДИН РАЗ в ответе)

Изоляция данных по `tenant_id` обеспечивается на уровне всех остальных
эндпоинтов через `TenantDep` — этому модулю об этом думать не нужно.
"""

from __future__ import annotations

import re
import secrets
import string
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import SessionDep, SuperAdminDep, TenantAdminDep, TenantDep
from app.bot_defaults import DEFAULT_HELP_TEMPLATE, render_text
from app.db.models.core import Bot, BotStatus, Chat, Tenant, User, UserRole
from app.services.audit_service import write_audit
from app.services.auth import find_email_owner, hash_password
from app.services.tenant_seed import (
    seed_emergency_defaults,
    seed_moderation_defaults,
)

router = APIRouter(prefix="/tenants", tags=["tenants"])


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_ALLOWED_PWD_CHARS = string.ascii_letters + string.digits + "-_!?"


def _gen_password(length: int = 18) -> str:
    return "".join(secrets.choice(_ALLOWED_PWD_CHARS) for _ in range(length))


# ─── Schemas ──────────────────────────────────────────────────────────────


class TenantCounters(BaseModel):
    users: int
    bots_active: int
    chats: int


class TenantOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    timezone: str
    description: str | None
    created_at: datetime
    counters: TenantCounters

    model_config = {"from_attributes": True}


class TenantProfileOut(BaseModel):
    """Профиль своего тенанта для tenant_admin (без счётчиков и cross-tenant полей)."""
    id: uuid.UUID
    slug: str
    name: str
    timezone: str
    description: str | None
    welcome_intro: str | None
    welcome_intro_effective: str
    """Так выглядит первая строка приветствия фактически
    (с подставленным {tenant_name}, без {bot_handle} — он зависит от бота)."""
    help_text: str | None
    help_text_effective: str
    """Так выглядит ответ на «помощь» (с подставленным {tenant_name};
    {bot_handle} оставлен как есть — зависит от бота)."""


class TenantProfilePatch(BaseModel):
    """Редактируемые поля профиля своего тенанта (tenant_admin+).

    Имя/слаг/таймзону не трогаем — менять их через UI пилотных УК опасно,
    они влияют на ссылки, аудит и идентификацию. При необходимости — superadmin
    меняет руками в БД.
    """
    description: str | None = Field(default=None, max_length=2000)
    welcome_intro: str | None = Field(default=None, max_length=500)
    help_text: str | None = Field(default=None, max_length=2000)


def _render_welcome_intro(template: str | None, tenant_name: str) -> str:
    """Подставить {tenant_name} в шаблон или вернуть дефолтную строку."""
    if template and template.strip():
        return template.replace("{tenant_name}", tenant_name)
    return f"👋 Здравствуйте! Я бот «Домовой Макс» от УК {tenant_name}."


def _render_help_text(template: str | None, tenant_name: str) -> str:
    """Подставить {tenant_name} в шаблон помощи или вернуть дефолт.

    {bot_handle} оставляем как есть — он зависит от конкретного бота и в
    предпросмотре подставляется на стороне UI.
    """
    tpl = template if (template and template.strip()) else DEFAULT_HELP_TEMPLATE
    return render_text(tpl, tenant_name, "{bot_handle}")


class CreateAdminInline(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    role: UserRole = UserRole.tenant_admin

    @field_validator("role")
    @classmethod
    def _check_role(cls, v: UserRole) -> UserRole:
        if v == UserRole.superadmin:
            raise ValueError("Нельзя создать superadmin через онбординг тенанта")
        return v


class TenantCreate(BaseModel):
    slug: str = Field(min_length=3, max_length=64)
    name: str = Field(min_length=1, max_length=255)
    timezone: str = Field(default="Europe/Moscow", max_length=64)
    description: str | None = None
    seed_moderation: bool = True
    seed_emergency: bool = True
    create_admin: CreateAdminInline | None = None

    @field_validator("slug")
    @classmethod
    def _check_slug(cls, v: str) -> str:
        v = v.strip().lower()
        if not _SLUG_RE.match(v):
            raise ValueError(
                "Slug: только латиница/цифры/дефис, 3-64 символа, начинается и заканчивается буквой/цифрой"
            )
        return v


class TenantOnboardResult(BaseModel):
    tenant: TenantOut
    admin_user_id: uuid.UUID | None = None
    admin_email: str | None = None
    admin_temporary_password: str | None = None
    seed_report: dict


# ─── Helpers ──────────────────────────────────────────────────────────────


async def _tenant_with_counters(session: AsyncSession, tenant: Tenant) -> TenantOut:
    users_count = (await session.execute(
        select(func.count()).select_from(User).where(User.tenant_id == tenant.id)
    )).scalar_one()
    bots_active = (await session.execute(
        select(func.count()).select_from(Bot).where(
            Bot.tenant_id == tenant.id,
            Bot.status == BotStatus.active,
        )
    )).scalar_one()
    chats_count = (await session.execute(
        select(func.count()).select_from(Chat).where(Chat.tenant_id == tenant.id)
    )).scalar_one()
    return TenantOut(
        id=tenant.id, slug=tenant.slug, name=tenant.name,
        timezone=tenant.timezone, description=tenant.description,
        created_at=tenant.created_at,
        counters=TenantCounters(
            users=users_count, bots_active=bots_active, chats=chats_count,
        ),
    )


# ─── Endpoints ────────────────────────────────────────────────────────────


@router.get("/me", response_model=TenantProfileOut)
async def get_my_tenant(actor: TenantAdminDep, tenant: TenantDep):
    """Профиль своего тенанта (для страницы /settings)."""
    name = tenant.name
    intro = (tenant.welcome_intro or "").strip() or None
    effective = _render_welcome_intro(intro, name)
    help_raw = (tenant.help_text or "").strip() or None
    help_effective = _render_help_text(help_raw, name)
    return TenantProfileOut(
        id=tenant.id, slug=tenant.slug, name=tenant.name,
        timezone=tenant.timezone, description=tenant.description,
        welcome_intro=intro,
        welcome_intro_effective=effective,
        help_text=help_raw,
        help_text_effective=help_effective,
    )


@router.patch("/me", response_model=TenantProfileOut)
async def update_my_tenant(
    payload: TenantProfilePatch,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    """Изменить description / welcome_intro своего тенанта (tenant_admin+).

    Пустая строка / отсутствие поля = сброс на дефолт (NULL в БД).
    """
    changes: dict[str, dict[str, str | None]] = {}

    if payload.description is not None:
        new_desc = payload.description.strip() or None
        if new_desc != tenant.description:
            changes["description"] = {"old": tenant.description, "new": new_desc}
            tenant.description = new_desc

    if payload.welcome_intro is not None:
        new_intro = payload.welcome_intro.strip() or None
        if new_intro != tenant.welcome_intro:
            changes["welcome_intro"] = {
                "old": tenant.welcome_intro,
                "new": new_intro,
            }
            tenant.welcome_intro = new_intro

    if payload.help_text is not None:
        new_help = payload.help_text.strip() or None
        if new_help != tenant.help_text:
            changes["help_text"] = {
                "old": tenant.help_text,
                "new": new_help,
            }
            tenant.help_text = new_help

    if changes:
        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="tenant.profile_update", target_type="tenant",
            target_id=str(tenant.id),
            payload={"changes": changes},
        )
        await session.commit()
        await session.refresh(tenant)

    intro = (tenant.welcome_intro or "").strip() or None
    effective = _render_welcome_intro(intro, tenant.name)
    help_raw = (tenant.help_text or "").strip() or None
    help_effective = _render_help_text(help_raw, tenant.name)
    return TenantProfileOut(
        id=tenant.id, slug=tenant.slug, name=tenant.name,
        timezone=tenant.timezone, description=tenant.description,
        welcome_intro=intro,
        welcome_intro_effective=effective,
        help_text=help_raw,
        help_text_effective=help_effective,
    )


@router.get("", response_model=list[TenantOut])
async def list_tenants(actor: SuperAdminDep, session: SessionDep):
    """Список всех тенантов с счётчиками (только superadmin)."""
    rows = (await session.execute(
        select(Tenant).order_by(Tenant.created_at.asc())
    )).scalars().all()
    return [await _tenant_with_counters(session, t) for t in rows]


@router.post("", response_model=TenantOnboardResult, status_code=status.HTTP_201_CREATED)
async def create_tenant(
    payload: TenantCreate,
    actor: SuperAdminDep,
    session: SessionDep,
):
    """Создать тенант + опциональный сидинг + опциональный первый tenant_admin.

    Атомарно: при ошибке на любом шаге транзакция откатывается.
    """
    existing = (await session.execute(
        select(Tenant).where(Tenant.slug == payload.slug)
    )).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Тенант со slug '{payload.slug}' уже существует",
        )

    tenant = Tenant(
        slug=payload.slug,
        name=payload.name.strip(),
        timezone=payload.timezone.strip() or "Europe/Moscow",
        description=(payload.description or "").strip() or None,
        settings={},
    )
    session.add(tenant)
    await session.flush()

    seed_report: dict = {}
    if payload.seed_moderation:
        rep = await seed_moderation_defaults(session, tenant.id)
        seed_report.update(rep)
    if payload.seed_emergency:
        rep = await seed_emergency_defaults(session, tenant.id)
        seed_report.update(rep)

    admin_user_id = None
    admin_email = None
    admin_pwd = None
    if payload.create_admin is not None:
        ca = payload.create_admin
        email = ca.email.strip().lower()
        if "@" not in email or "." not in email.split("@", 1)[1]:
            raise HTTPException(status_code=400, detail="Похоже, это не email")
        # Проверять дубль в пределах tenant.id бессмысленно — тенант только что
        # создан и юзеров в нём нет. Email обязан быть уникален глобально: вход
        # идёт по одному email без выбора кабинета (см. login).
        owner = await find_email_owner(session, email)
        if owner is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Email уже занят в кабинете «{owner[1]}». Вход в консоль "
                       f"общий для всех кабинетов, поэтому адрес должен быть "
                       f"уникальным — укажите другой.",
            )
        admin_pwd = _gen_password()
        admin_user = User(
            tenant_id=tenant.id,
            email=email,
            password_hash=hash_password(admin_pwd),
            role=ca.role,
            is_active=True,
        )
        session.add(admin_user)
        await session.flush()
        admin_user_id = admin_user.id
        admin_email = email

        await write_audit(
            session, tenant_id=tenant.id, actor_user_id=actor.user_id,
            action="user.create", target_type="user", target_id=str(admin_user.id),
            payload={"email": email, "role": ca.role.value, "via": "tenant.onboard"},
        )

    await write_audit(
        session, tenant_id=tenant.id, actor_user_id=actor.user_id,
        action="tenant.create", target_type="tenant", target_id=str(tenant.id),
        payload={
            "slug": tenant.slug, "name": tenant.name, "timezone": tenant.timezone,
            "seed_moderation": payload.seed_moderation,
            "seed_emergency": payload.seed_emergency,
            "create_admin": payload.create_admin is not None,
            "seed_report": seed_report,
        },
    )

    await session.commit()
    await session.refresh(tenant)

    return TenantOnboardResult(
        tenant=await _tenant_with_counters(session, tenant),
        admin_user_id=admin_user_id,
        admin_email=admin_email,
        admin_temporary_password=admin_pwd,
        seed_report=seed_report,
    )
