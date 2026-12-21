"""Startup-reaper зависших рассылок.

Рестарт web посреди рассылки оставлял `Broadcast.status='sending'` навсегда:
tick планировщика подбирает только `queued`, а `BroadcastExecutor` уже
захватил запись и не дожил до финального статуса.

На старте приложения такие записи старше N минут переводятся в `failed`
(решение: НЕ requeue — иначе задвоим доставку тем чатам, куда сообщение
успело уйти). Действие пишется в `audit_log` (`broadcast.reap`,
actor_user_id=None — системное).

`queued`-рассылки старше суток не трогаем: это симптом мёртвого
планировщика, лечится watchdog'ом поллеров, а не сменой статуса
(пользователь мог сознательно отложить отправку). Только считаем и логируем.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import structlog
from sqlalchemy import func, select, update

from app.config import settings
from app.db.models.broadcast import Broadcast, BroadcastStatus
from app.db.session import AsyncSessionLocal
from app.services.audit_service import write_audit

log = structlog.get_logger()

DEFAULT_STALE_SENDING_MINUTES = 30
STALE_QUEUED_AFTER = timedelta(days=1)
_REAP_ERROR = "reaper: рассылка зависла в статусе sending (рестарт web?), помечена failed"


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def stale_cutoff(now: datetime, older_than_minutes: int) -> datetime:
    return now - timedelta(minutes=older_than_minutes)


async def reap_stale_sending(
    *,
    older_than_minutes: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> list[uuid.UUID]:
    """Перевести зависшие `sending` в `failed`. Возвращает id затронутых.

    Один атомарный `UPDATE ... RETURNING` — гонки с живым планировщиком нет
    (он такие записи всё равно не подбирает). Audit — в той же транзакции.
    """
    if older_than_minutes is None:
        older_than_minutes = settings.broadcast_reap_stale_sending_minutes
    factory = session_factory or AsyncSessionLocal
    cutoff = stale_cutoff(now or _utcnow(), older_than_minutes)

    async with factory() as s:
        async with s.begin():
            rows = (
                await s.execute(
                    update(Broadcast)
                    .where(
                        Broadcast.status == BroadcastStatus.sending,
                        Broadcast.updated_at < cutoff,
                    )
                    .values(status=BroadcastStatus.failed, error=_REAP_ERROR)
                    .returning(Broadcast.id, Broadcast.tenant_id)
                )
            ).all()
            for broadcast_id, tenant_id in rows:
                await write_audit(
                    s,
                    tenant_id=tenant_id,
                    actor_user_id=None,
                    action="broadcast.reap",
                    target_type="broadcast",
                    target_id=str(broadcast_id),
                    payload={
                        "previous_status": BroadcastStatus.sending.value,
                        "new_status": BroadcastStatus.failed.value,
                        "reason": "stale_sending",
                        "older_than_minutes": older_than_minutes,
                        "cutoff": cutoff.isoformat(),
                    },
                )

    ids = [row[0] for row in rows]
    if ids:
        log.warning(
            "broadcast.reaper.reaped",
            count=len(ids),
            older_than_minutes=older_than_minutes,
            broadcast_ids=[str(i) for i in ids],
        )
    return ids


async def count_stale_queued(
    *,
    older_than: timedelta = STALE_QUEUED_AFTER,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> int:
    """Сколько `queued` висит дольше суток — индикатор мёртвого планировщика."""
    factory = session_factory or AsyncSessionLocal
    cutoff = (now or _utcnow()) - older_than
    async with factory() as s:
        total = (
            await s.execute(
                select(func.count())
                .select_from(Broadcast)
                .where(
                    Broadcast.status == BroadcastStatus.queued,
                    Broadcast.created_at < cutoff,
                )
            )
        ).scalar_one()
    return int(total or 0)
