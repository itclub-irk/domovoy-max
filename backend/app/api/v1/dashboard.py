"""Дашборд тенанта: KPI и алерты."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.v1.deps import AdminDep, SessionDep, TenantDep
from app.db.models.broadcast import Broadcast, BroadcastStatus
from app.db.models.core import Bot, Chat
from app.db.models.emergency import EmergencyContact, TriggerLog
from app.db.models.moderation import MuteState, Violation
from app.services.mute_semantics import active_mute_clause

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


class DashboardCounters(BaseModel):
    period: str
    violations_total: int
    violations_deleted: int
    mutes_active: int
    emergency_triggers: int
    broadcasts_sent: int
    broadcasts_scheduled: int


class DashboardAlert(BaseModel):
    kind: str
    severity: str  # info | warning | error
    message: str


class DashboardResponse(BaseModel):
    tenant_slug: str
    tenant_name: str
    bots: int
    chats: int
    counters: DashboardCounters
    alerts: list[DashboardAlert]


def _period_to_from(period: str, now: datetime) -> datetime:
    if period == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        return now - timedelta(days=7)
    if period == "month":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return now - timedelta(days=1)


async def _count_active_mutes(session, tenant_id: uuid.UUID, now: datetime) -> int:
    return (await session.execute(
        select(func.count()).select_from(MuteState).where(
            MuteState.tenant_id == tenant_id,
            active_mute_clause(now),
        )
    )).scalar_one()


@router.get("", response_model=DashboardResponse)
async def get_dashboard(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    period: str = "today",
) -> DashboardResponse:
    now = datetime.now(tz=timezone.utc)
    period_from = _period_to_from(period, now)

    bots = (await session.execute(
        select(func.count()).select_from(Bot).where(Bot.tenant_id == tenant.id)
    )).scalar_one()
    chats = (await session.execute(
        select(func.count()).select_from(Chat).where(
            Chat.tenant_id == tenant.id, Chat.is_active.is_(True)
        )
    )).scalar_one()

    violations_total = (await session.execute(
        select(func.count()).select_from(Violation).where(
            Violation.tenant_id == tenant.id,
            Violation.ts >= period_from,
        )
    )).scalar_one()
    violations_deleted = (await session.execute(
        select(func.count()).select_from(Violation).where(
            Violation.tenant_id == tenant.id,
            Violation.ts >= period_from,
            Violation.action_taken.is_not(None),
            Violation.action_taken.notin_(["whitelisted", "shadow"]),
        )
    )).scalar_one()
    mutes_active = await _count_active_mutes(session, tenant.id, now)
    emergency_triggers = (await session.execute(
        select(func.count()).select_from(TriggerLog).where(
            TriggerLog.tenant_id == tenant.id,
            TriggerLog.ts >= period_from,
            TriggerLog.status == "responded",
        )
    )).scalar_one()
    # Fan-out: дочерние рассылки не считаем отдельно — иначе одна логическая
    # рассылка по нескольким ботам даст N+1 в счётчиках дашборда.
    broadcasts_sent = (await session.execute(
        select(func.count()).select_from(Broadcast).where(
            Broadcast.tenant_id == tenant.id,
            Broadcast.parent_id.is_(None),
            Broadcast.sent_at.is_not(None),
            Broadcast.sent_at >= period_from,
        )
    )).scalar_one()
    broadcasts_scheduled = (await session.execute(
        select(func.count()).select_from(Broadcast).where(
            Broadcast.tenant_id == tenant.id,
            Broadcast.parent_id.is_(None),
            Broadcast.status == BroadcastStatus.queued,
            Broadcast.scheduled_at.is_not(None),
        )
    )).scalar_one()

    alerts: list[DashboardAlert] = []
    pending_contacts = (await session.execute(
        select(EmergencyContact.code).where(
            EmergencyContact.tenant_id == tenant.id,
            EmergencyContact.active.is_(False),
        )
    )).scalars().all()
    if pending_contacts:
        # Один code может встречаться дважды: общая запись кабинета + своя у
        # бота (юрлицо со своей АДС). В алерте показываем код один раз.
        codes = list(dict.fromkeys(pending_contacts))
        alerts.append(DashboardAlert(
            kind="emergency.contact.missing",
            severity="warning",
            message=f"Не задан(ы) контакт(ы): {', '.join(codes)}",
        ))

    # Алерт: активные групповые чаты, где бот НЕ модератор. Без прав
    # модерация молча не работает — это типовая проблема при подключении УК.
    no_rights_count = (await session.execute(
        select(func.count()).select_from(Chat).where(
            Chat.tenant_id == tenant.id,
            Chat.status == "active",
            Chat.chat_type != "dialog",
            Chat.bot_has_admin_rights.is_(False),
        )
    )).scalar_one()
    if no_rights_count:
        alerts.append(DashboardAlert(
            kind="chat.bot_no_admin_rights",
            severity="warning",
            message=(
                f"В {no_rights_count} активн(ых/ом) чат(ах/е) бот не админ — "
                f"модерация мата и удаление сообщений работать не будут. "
                f"Передайте боту роль администратора в настройках чата МАКС."
            ),
        ))

    return DashboardResponse(
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        bots=bots,
        chats=chats,
        counters=DashboardCounters(
            period=period,
            violations_total=violations_total,
            violations_deleted=violations_deleted,
            mutes_active=mutes_active,
            emergency_triggers=emergency_triggers,
            broadcasts_sent=broadcasts_sent,
            broadcasts_scheduled=broadcasts_scheduled,
        ),
        alerts=alerts,
    )
