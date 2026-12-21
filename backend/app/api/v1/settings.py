"""Эндпоинт /me — кто я."""
from __future__ import annotations
from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select
from app.api.v1.deps import PrincipalDep, TenantDep
from app.db.models.core import User
from app.db.session import AsyncSessionLocal

router = APIRouter(tags=["settings"])

class MeResponse(BaseModel):
    role: str
    tenant_slug: str
    tenant_name: str
    tenant_timezone: str
    email: str | None = None
    is_admin_token: bool = False
    totp_enabled: bool = False


@router.get("/me", response_model=MeResponse)
async def whoami(p: PrincipalDep, tenant: TenantDep) -> MeResponse:
    totp_enabled = False
    if p.user_id is not None:
        async with AsyncSessionLocal() as s:
            u = (await s.execute(select(User).where(User.id == p.user_id))).scalar_one_or_none()
            totp_enabled = bool(u and u.totp_enabled)
    return MeResponse(
        role=p.role.value,
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        tenant_timezone=tenant.timezone,
        email=p.email,
        is_admin_token=p.is_admin_token,
        totp_enabled=totp_enabled,
    )
