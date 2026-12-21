"""Ретенция персональных и диагностических данных.

Правила (значения — в `app/config.py`, поля `retention_*`):
- `violation.message_text` — контекст сообщения для разбора кейса; обнуляется
  через 90 дней, сама запись нарушения остаётся (нужна для статистики и мутов);
- `ai_log` — вопросы/ответы LLM, удаляется через 90 дней;
- `audit_log` — журнал действий, удаляется через 365 дней;
- `emergency_trigger_log` — срабатывания экстренных служб, 180 дней.

Удаление идёт пачками (`retention_batch_size`), в отдельной транзакции на
пачку: большой `DELETE` одним запросом держит блокировки и раздувает WAL.
`UPDATE` текста нарушений фильтруется по `message_text IS NOT NULL`, чтобы
повторный проход не переписывал уже очищенные строки.

После очистки пишется одна audit-запись `retention.purge` (системное
действие) со счётчиками. Audit пишется ПОСЛЕ удаления audit-лога — новая
запись гарантированно моложе cutoff и не будет удалена в этом же проходе.

Запуск — фоновая задача в `app/main.py` (`run_forever`), раз в
`retention_run_interval_sec` (сутки).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import structlog
from sqlalchemy import delete, select, update

from app.config import settings
from app.db.models.ai import AiLog
from app.db.models.core import AuditLog
from app.db.models.emergency import TriggerLog
from app.db.models.moderation import Violation
from app.db.session import AsyncSessionLocal
from app.services.audit_service import write_audit_autocommit

log = structlog.get_logger()


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def _cutoff(now: datetime, older_than_days: int) -> datetime:
    return now - timedelta(days=older_than_days)


def _batched_ids(model: Any, *conditions: Any, batch_size: int):
    """Подзапрос `id IN (SELECT id FROM (… LIMIT n))`.

    Прямой `LIMIT` внутри `IN (...)` PostgreSQL не допускает, поэтому
    подзапрос обёрнут в производную таблицу.
    """
    inner = select(model.id).where(*conditions).limit(batch_size).subquery()
    return select(inner.c.id)


async def purge_violation_texts(
    *,
    older_than_days: int | None = None,
    batch_size: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> int:
    """Обнулить `violation.message_text` старше N дней. Возвращает счётчик."""
    days = (
        settings.retention_violation_text_days
        if older_than_days is None
        else older_than_days
    )
    batch = settings.retention_batch_size if batch_size is None else batch_size
    factory = session_factory or AsyncSessionLocal
    cutoff = _cutoff(now or _utcnow(), days)

    total = 0
    while True:
        ids = _batched_ids(
            Violation,
            Violation.message_text.is_not(None),
            Violation.ts < cutoff,
            batch_size=batch,
        )
        stmt = (
            update(Violation)
            .where(Violation.id.in_(ids))
            .values(message_text=None)
        )
        async with factory() as session:
            async with session.begin():
                result = await session.execute(stmt)
                affected = result.rowcount or 0
        total += affected
        if not affected:
            break
    return total


async def _purge_rows(
    model: Any,
    *,
    batch_size: int,
    cutoff: datetime,
    factory: Callable[[], Any],
) -> int:
    total = 0
    while True:
        ids = _batched_ids(model, model.ts < cutoff, batch_size=batch_size)
        stmt = delete(model).where(model.id.in_(ids))
        async with factory() as session:
            async with session.begin():
                result = await session.execute(stmt)
                affected = result.rowcount or 0
        total += affected
        if not affected:
            break
    return total


async def purge_ai_log(
    *,
    older_than_days: int | None = None,
    batch_size: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> int:
    days = settings.retention_ai_log_days if older_than_days is None else older_than_days
    batch = settings.retention_batch_size if batch_size is None else batch_size
    factory = session_factory or AsyncSessionLocal
    return await _purge_rows(
        AiLog,
        batch_size=batch,
        cutoff=_cutoff(now or _utcnow(), days),
        factory=factory,
    )


async def purge_audit_log(
    *,
    older_than_days: int | None = None,
    batch_size: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> int:
    days = (
        settings.retention_audit_log_days if older_than_days is None else older_than_days
    )
    batch = settings.retention_batch_size if batch_size is None else batch_size
    factory = session_factory or AsyncSessionLocal
    return await _purge_rows(
        AuditLog,
        batch_size=batch,
        cutoff=_cutoff(now or _utcnow(), days),
        factory=factory,
    )


async def purge_trigger_log(
    *,
    older_than_days: int | None = None,
    batch_size: int | None = None,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> int:
    days = (
        settings.retention_trigger_log_days
        if older_than_days is None
        else older_than_days
    )
    batch = settings.retention_batch_size if batch_size is None else batch_size
    factory = session_factory or AsyncSessionLocal
    return await _purge_rows(
        TriggerLog,
        batch_size=batch,
        cutoff=_cutoff(now or _utcnow(), days),
        factory=factory,
    )


async def run_retention_purge(
    *,
    now: datetime | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, int]:
    """Один проход ретенции по всем таблицам. Возвращает счётчики."""
    moment = now or _utcnow()
    factory = session_factory or AsyncSessionLocal

    violation_texts = await purge_violation_texts(now=moment, session_factory=factory)
    ai_log = await purge_ai_log(now=moment, session_factory=factory)
    trigger_log = await purge_trigger_log(now=moment, session_factory=factory)
    audit_log = await purge_audit_log(now=moment, session_factory=factory)

    counters = {
        "violation_texts_cleared": violation_texts,
        "ai_log_deleted": ai_log,
        "trigger_log_deleted": trigger_log,
        "audit_log_deleted": audit_log,
    }
    # Пишем ПОСЛЕ очистки audit_log: новая запись не попадает под cutoff.
    await write_audit_autocommit(
        tenant_id=None,
        actor_user_id=None,
        action="retention.purge",
        payload=counters,
    )
    log.info("retention.purge.done", **counters)
    return counters


async def run_forever() -> None:
    """Фоновый цикл ретенции (отменяется при остановке приложения)."""
    while True:
        try:
            await run_retention_purge()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("retention.purge.failed")
        await asyncio.sleep(settings.retention_run_interval_sec)
