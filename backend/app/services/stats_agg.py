"""Ежедневная агрегация статистики тенанта (M1 «Аналитика и дашборд»).

Raw-события не храним: раз в сутки считаем дельты за прошедший день и кладём
их в `stats_daily` (одна строка на метрику). Чтение — `app/api/v1/stats.py`.

День — календарные сутки UTC: `[00:00, 24:00)`. Снапшот пишется за ВЧЕРА
(сегодняшний день ещё не закончился), при старте процесса — backfill
последних `settings.stats_backfill_days` дней; уже посчитанные дни не
пересчитываются, кроме вчерашнего (его пересчитываем всегда — данные могли
догрузиться).

Почему такие источники:
- `active_chats` — `chats.status='active'`, созданные до конца дня. История
  статусов не ведётся, поэтому это состояние «на конец дня по текущим данным»;
- `bots_online` — боты со `status='active'`: реальный heartbeat поллеров
  в БД не хранится, отдельного признака «бот на связи» нет;
- `violations_spam` — инциденты антискам-детектора (`join_spam_incident`),
  а не сообщения: вида нарушения «спам» в `violation.kind` нет;
- `deliveries_ok` — «доставлено без ошибки»: `status IN ('sent','edited')`
  и `error IS NULL`; `deliveries_failed` — `status='failed'` по дате создания
  доставки (у провала нет `sent_at`);
- `broadcasts_sent` — только родительские рассылки (`parent_id IS NULL`),
  иначе fan-out по ботам завышает счётчик в число ботов.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable

import structlog
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.db.models.broadcast import Broadcast, BroadcastDelivery, DeliveryStatus
from app.db.models.core import Bot, BotStatus, Chat, Tenant
from app.db.models.moderation import Violation, ViolationKind
from app.db.models.region import JoinSpamIncident
from app.db.models.stats import StatsDaily, dims_hash
from app.db.session import AsyncSessionLocal

log = structlog.get_logger()

DEFAULT_SCOPE = "tenant"
EMPTY_DIMS_HASH = dims_hash({})

#: Метрики M1 (порядок — порядок записи в снапшот).
M1_METRICS: tuple[str, ...] = (
    "active_chats",
    "new_chats",
    "bots_online",
    "chats_with_admin",
    "coverage_ratio",
    "violations_total",
    "violations_profane",
    "violations_phishing",
    "violations_spam",
    "sanctions_warn",
    "sanctions_mute",
    "sanctions_kick",
    "sanctions_ban",
    "broadcasts_sent",
    "deliveries_ok",
    "deliveries_failed",
)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Границы суток UTC: [start, end)."""
    start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def utc_today(now: datetime | None = None) -> date:
    return (now or datetime.now(tz=timezone.utc)).date()


async def _count(session: Any, stmt: Any) -> float:
    return float((await session.execute(stmt)).scalar() or 0)


async def collect_metrics(
    session: Any, tenant_id: uuid.UUID, day: date
) -> dict[str, float]:
    """Посчитать все метрики M1 за день (без записи)."""
    start, end = day_bounds(day)
    day_filter = lambda col: (col >= start, col < end)  # noqa: E731

    active_chats = await _count(
        session,
        select(func.count())
        .select_from(Chat)
        .where(
            Chat.tenant_id == tenant_id,
            Chat.status == "active",
            Chat.created_at < end,
        ),
    )
    new_chats = await _count(
        session,
        select(func.count())
        .select_from(Chat)
        .where(Chat.tenant_id == tenant_id, *day_filter(Chat.created_at)),
    )
    bots_online = await _count(
        session,
        select(func.count())
        .select_from(Bot)
        .where(
            Bot.tenant_id == tenant_id,
            Bot.status == BotStatus.active,
            Bot.created_at < end,
        ),
    )
    group_chats = await _count(
        session,
        select(func.count())
        .select_from(Chat)
        .where(
            Chat.tenant_id == tenant_id,
            Chat.status == "active",
            Chat.chat_type != "dialog",
            Chat.created_at < end,
        ),
    )
    chats_with_admin = await _count(
        session,
        select(func.count())
        .select_from(Chat)
        .where(
            Chat.tenant_id == tenant_id,
            Chat.status == "active",
            Chat.chat_type != "dialog",
            Chat.bot_has_admin_rights.is_(True),
            Chat.created_at < end,
        ),
    )
    coverage_ratio = (chats_with_admin / group_chats) if group_chats else 0.0

    violations_total = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(Violation.tenant_id == tenant_id, *day_filter(Violation.ts)),
    )
    violations_profane = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(
            Violation.tenant_id == tenant_id,
            Violation.kind == ViolationKind.profanity,
            *day_filter(Violation.ts),
        ),
    )
    violations_phishing = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(
            Violation.tenant_id == tenant_id,
            Violation.kind == ViolationKind.phishing,
            *day_filter(Violation.ts),
        ),
    )
    violations_spam = await _count(
        session,
        select(func.count())
        .select_from(JoinSpamIncident)
        .where(
            JoinSpamIncident.tenant_id == tenant_id,
            *day_filter(JoinSpamIncident.created_at),
        ),
    )

    sanctions_warn = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(
            Violation.tenant_id == tenant_id,
            Violation.action_taken == "warn",
            *day_filter(Violation.ts),
        ),
    )
    sanctions_mute = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(
            Violation.tenant_id == tenant_id,
            Violation.action_taken.like("mute%"),
            *day_filter(Violation.ts),
        ),
    )
    sanctions_kick = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(
            Violation.tenant_id == tenant_id,
            Violation.action_taken == "kick",
            *day_filter(Violation.ts),
        ),
    )
    sanctions_ban = await _count(
        session,
        select(func.count())
        .select_from(Violation)
        .where(
            Violation.tenant_id == tenant_id,
            Violation.action_taken == "ban",
            *day_filter(Violation.ts),
        ),
    )

    broadcasts_sent = await _count(
        session,
        select(func.count())
        .select_from(Broadcast)
        .where(
            Broadcast.tenant_id == tenant_id,
            Broadcast.parent_id.is_(None),
            Broadcast.sent_at.is_not(None),
            *day_filter(Broadcast.sent_at),
        ),
    )
    deliveries_ok = await _count(
        session,
        select(func.count())
        .select_from(BroadcastDelivery)
        .join(Broadcast, Broadcast.id == BroadcastDelivery.broadcast_id)
        .where(
            Broadcast.tenant_id == tenant_id,
            BroadcastDelivery.status.in_(
                (DeliveryStatus.sent.value, DeliveryStatus.edited.value)
            ),
            BroadcastDelivery.error.is_(None),
            *day_filter(BroadcastDelivery.sent_at),
        ),
    )
    deliveries_failed = await _count(
        session,
        select(func.count())
        .select_from(BroadcastDelivery)
        .join(Broadcast, Broadcast.id == BroadcastDelivery.broadcast_id)
        .where(
            Broadcast.tenant_id == tenant_id,
            BroadcastDelivery.status == DeliveryStatus.failed.value,
            *day_filter(BroadcastDelivery.created_at),
        ),
    )

    return {
        "active_chats": active_chats,
        "new_chats": new_chats,
        "bots_online": bots_online,
        "chats_with_admin": chats_with_admin,
        "coverage_ratio": coverage_ratio,
        "violations_total": violations_total,
        "violations_profane": violations_profane,
        "violations_phishing": violations_phishing,
        "violations_spam": violations_spam,
        "sanctions_warn": sanctions_warn,
        "sanctions_mute": sanctions_mute,
        "sanctions_kick": sanctions_kick,
        "sanctions_ban": sanctions_ban,
        "broadcasts_sent": broadcasts_sent,
        "deliveries_ok": deliveries_ok,
        "deliveries_failed": deliveries_failed,
    }


def build_upsert(
    tenant_id: uuid.UUID,
    day: date,
    metrics: dict[str, float],
    *,
    scope: str = DEFAULT_SCOPE,
    dims: dict[str, Any] | None = None,
) -> Any:
    """INSERT … ON CONFLICT (uq_stats_daily) DO UPDATE — идемпотентная запись."""
    dims = dims or {}
    digest = dims_hash(dims)
    rows = [
        {
            "tenant_id": tenant_id,
            "date": day,
            "scope": scope,
            "dims": dims,
            "dims_hash": digest,
            "metric": metric,
            "value": value,
        }
        for metric, value in metrics.items()
    ]
    stmt = pg_insert(StatsDaily).values(rows)
    return stmt.on_conflict_do_update(
        constraint="uq_stats_daily",
        set_={"value": stmt.excluded.value, "updated_at": func.now()},
    )


async def compute_daily(
    tenant_id: uuid.UUID,
    day: date,
    *,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, float]:
    """Посчитать и записать снапшот тенанта за день. Возвращает метрики."""
    factory = session_factory or AsyncSessionLocal
    async with factory() as session:
        async with session.begin():
            metrics = await collect_metrics(session, tenant_id, day)
            await session.execute(build_upsert(tenant_id, day, metrics))
    log.info("stats.computed", tenant_id=str(tenant_id), day=day.isoformat())
    return metrics


async def _has_snapshot(day: date, factory: Callable[[], Any]) -> bool:
    async with factory() as session:
        exists = (
            await session.execute(
                select(func.count())
                .select_from(StatsDaily)
                .where(StatsDaily.date == day)
            )
        ).scalar()
    return bool(exists)


async def compute_all_tenants(
    day: date, *, session_factory: Callable[[], Any] | None = None
) -> dict[str, int]:
    """Снапшот за день по всем тенантам. Ошибка одного тенанта не валит проход."""
    factory = session_factory or AsyncSessionLocal
    async with factory() as session:
        tenant_ids = (await session.execute(select(Tenant.id))).scalars().all()

    ok = failed = 0
    for tenant_id in tenant_ids:
        try:
            await compute_daily(tenant_id, day, session_factory=factory)
            ok += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            failed += 1
            log.exception(
                "stats.tenant_failed",
                tenant_id=str(tenant_id),
                day=day.isoformat(),
            )
    return {"tenants_ok": ok, "tenants_failed": failed}


async def run_backfill(
    days: int | None = None,
    *,
    today: date | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, int]:
    """Досчитать пропущенные дни за последние N (по умолчанию 90).

    Вчерашний день пересчитывается всегда, более старые уже посчитанные —
    пропускаются.
    """
    depth = settings.stats_backfill_days if days is None else days
    factory = session_factory or AsyncSessionLocal
    anchor = today or utc_today()

    computed = skipped = tenants_failed = 0
    for offset in range(1, depth + 1):
        day = anchor - timedelta(days=offset)
        if offset != 1 and await _has_snapshot(day, factory):
            skipped += 1
            continue
        result = await compute_all_tenants(day, session_factory=factory)
        computed += result["tenants_ok"]
        tenants_failed += result["tenants_failed"]

    counters = {
        "days_requested": depth,
        "days_skipped": skipped,
        "snapshots_written": computed,
        "tenants_failed": tenants_failed,
    }
    log.info("stats.backfill.done", **counters)
    return counters


async def run_forever() -> None:
    """Фоновый цикл: backfill при старте, затем вчерашний день раз в сутки."""
    if not settings.stats_enabled:
        log.info("stats.disabled")
        return
    try:
        await run_backfill()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("stats.backfill.failed")

    while True:
        try:
            yesterday = utc_today() - timedelta(days=1)
            await compute_all_tenants(yesterday)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("stats.daily.failed")
        await asyncio.sleep(settings.stats_run_interval_sec)
