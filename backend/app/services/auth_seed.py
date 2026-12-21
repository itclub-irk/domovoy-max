"""Сид первого суперадмина при старте приложения.

Создаёт пользователя с ролью superadmin, привязанного к default-тенанту,
если в БД нет ни одного активного пользователя. Использует креды из env:
SEED_SUPERADMIN_EMAIL и SEED_SUPERADMIN_PASSWORD. Если пусто — не сидит.

На проде после первой инициализации env-креды лучше очистить.
"""

from __future__ import annotations

import structlog
from sqlalchemy import func, select

from app.config import settings
from app.db.models.core import Tenant, User, UserRole
from app.db.session import AsyncSessionLocal
from app.services.auth import hash_password

log = structlog.get_logger()


async def ensure_initial_superadmin() -> None:
    email = (settings.seed_superadmin_email or "").strip().lower()
    password = settings.seed_superadmin_password or ""
    if not email or not password:
        log.info("auth_seed.skipped", reason="SEED_SUPERADMIN_EMAIL/PASSWORD not configured")
        return

    async with AsyncSessionLocal() as s:
        async with s.begin():
            count = (await s.execute(select(func.count()).select_from(User))).scalar_one()
            if count > 0:
                log.info("auth_seed.skipped", reason="users already exist", count=count)
                return

            tenant = (
                await s.execute(
                    select(Tenant).where(Tenant.slug == settings.default_tenant_slug)
                )
            ).scalar_one_or_none()
            if tenant is None:
                log.warning(
                    "auth_seed.no_tenant",
                    tenant_slug=settings.default_tenant_slug,
                )
                return

            u = User(
                tenant_id=tenant.id,
                email=email,
                password_hash=hash_password(password),
                role=UserRole.superadmin,
                is_active=True,
            )
            s.add(u)
        log.info(
            "auth_seed.superadmin_created",
            email=email,
            tenant_slug=tenant.slug,
        )
