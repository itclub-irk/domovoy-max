"""APScheduler для рассылок.

Экземпляр на каждого активного бота (создаётся из MaxAdapter).

Один tick раз в 5 секунд:
- ищет Broadcast(bot_id=свой AND status=queued AND (scheduled_at IS NULL OR scheduled_at <= now())),
- для каждого запускает BroadcastExecutor.execute в asyncio.create_task.
Захват рассылки атомарный (см. BroadcastExecutor.execute): _running_ids —
лишь локальная оптимизация, полагаться на неё как на защиту от дублей нельзя.

scheduled_at IS NULL означает «отправить сейчас» — API кладёт такую запись,
а tick её подбирает в течение ≤TICK_SECONDS.

На пилоте — single-instance: один процесс web держит и polling, и scheduler.
В проде вынесем в отдельный сервис, чтобы scheduler не зависел от перезапусков
web-контейнера.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import or_, select

from app.db.models.broadcast import Broadcast, BroadcastStatus
from app.db.session import AsyncSessionLocal
from app.services.broadcast import BroadcastExecutor
from app.services.broadcast_fanout import has_children_exists

log = structlog.get_logger()

TICK_SECONDS = 5


class BroadcastScheduler:
    """Планировщик одного бота.

    Каждый MaxAdapter поднимает свой экземпляр со своим токеном, поэтому tick
    обязан забирать только рассылки СВОЕГО бота: иначе бот одной УК заберёт
    рассылку другой и не сможет её доставить (он не состоит в тех чатах).
    """

    def __init__(self, *, executor: BroadcastExecutor, bot_id: uuid.UUID):
        self._executor = executor
        self._bot_id = bot_id
        self._scheduler = AsyncIOScheduler(timezone="UTC")
        self._running_ids: set[str] = set()

    def start(self) -> None:
        self._scheduler.add_job(
            self._tick,
            trigger=IntervalTrigger(seconds=TICK_SECONDS),
            id="broadcast_scheduler_tick",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(tz=timezone.utc),  # запустить сразу
        )
        self._scheduler.start()
        log.info("broadcast_scheduler.started", tick_seconds=TICK_SECONDS)

    async def stop(self) -> None:
        try:
            self._scheduler.shutdown(wait=False)
        except Exception as exc:
            log.warning("broadcast_scheduler.shutdown_error", error=str(exc))
        log.info("broadcast_scheduler.stopped")

    async def _tick(self) -> None:
        try:
            now = datetime.now(tz=timezone.utc)
            async with AsyncSessionLocal() as s:
                rows = (
                    await s.execute(
                        select(Broadcast).where(
                            Broadcast.bot_id == self._bot_id,
                            Broadcast.status == BroadcastStatus.queued,
                            or_(
                                Broadcast.scheduled_at.is_(None),
                                Broadcast.scheduled_at <= now,
                            ),
                            # Fan-out родитель — только агрегат: его чаты живут
                            # в дочерних рассылках, исполнять нечего.
                            ~has_children_exists(),
                        ).limit(50)
                    )
                ).scalars().all()
            due = [r for r in rows if str(r.id) not in self._running_ids]
            if not due:
                return
            log.info("broadcast_scheduler.due", count=len(due))
            for bc in due:
                bid = str(bc.id)
                self._running_ids.add(bid)
                asyncio.create_task(self._run_one(bc.id, bid))
        except Exception:
            log.exception("broadcast_scheduler.tick_error")

    async def _run_one(self, broadcast_id, key: str) -> None:
        try:
            await self._executor.execute(broadcast_id)
        except Exception:
            log.exception("broadcast_scheduler.execute_error", broadcast_id=key)
        finally:
            self._running_ids.discard(key)
