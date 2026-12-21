"""REST API для аудит-лога."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.v1.deps import AdminDep, SessionDep, TenantDep
from app.db.models.core import AuditLog

router = APIRouter(prefix="/audit", tags=["audit"])


class AuditOut(BaseModel):
    id: uuid.UUID
    actor_user_id: uuid.UUID | None
    action: str
    target_type: str | None
    target_id: str | None
    payload: dict
    ip: str | None
    ts: datetime
    model_config = {"from_attributes": True}


class AuditListResponse(BaseModel):
    items: list[AuditOut]
    total: int
    limit: int
    offset: int


@router.get("", response_model=AuditListResponse)
async def list_audit(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    action: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    base = select(AuditLog).where(AuditLog.tenant_id == tenant.id)
    if action:
        base = base.where(AuditLog.action == action)
    if since is not None:
        base = base.where(AuditLog.ts >= since)
    if until is not None:
        base = base.where(AuditLog.ts <= until)
    total = (await session.execute(
        select(func.count()).select_from(base.subquery())
    )).scalar_one()
    rows = (await session.execute(
        base.order_by(AuditLog.ts.desc()).limit(limit).offset(offset)
    )).scalars().all()
    return AuditListResponse(items=rows, total=total, limit=limit, offset=offset)
