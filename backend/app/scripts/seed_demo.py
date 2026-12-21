"""Создаёт демонстрационный тенант без подключения к MAX."""

from __future__ import annotations

import asyncio

import structlog
from sqlalchemy import select

from app.config import settings
from app.db.models.core import AuditLog, Tenant
from app.db.session import AsyncSessionLocal

log = structlog.get_logger()

TENANT_SLUG = "demo"
TENANT_NAME = "Демонстрационная УК"


async def run() -> None:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            tenant = (
                await session.execute(select(Tenant).where(Tenant.slug == TENANT_SLUG))
            ).scalar_one_or_none()
            created = tenant is None
            if tenant is None:
                tenant = Tenant(
                    slug=TENANT_SLUG,
                    name=TENANT_NAME,
                    timezone=settings.emergency_timezone,
                    settings={},
                )
                session.add(tenant)
                await session.flush()
            session.add(
                AuditLog(
                    tenant_id=tenant.id,
                    action="seed.demo",
                    target_type="tenant",
                    target_id=str(tenant.id),
                    payload={"created": created},
                )
            )
        log.info("seed.demo.done", tenant_id=str(tenant.id), created=created)


if __name__ == "__main__":
    asyncio.run(run())
