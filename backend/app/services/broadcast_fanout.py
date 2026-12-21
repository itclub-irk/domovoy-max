"""Fan-out сегментной рассылки на несколько ботов тенанта.

Чат жёстко привязан к боту, поэтому сегмент, покрывающий чаты разных ботов,
нельзя отправить одним ботом. Решение: одна логическая рассылка-родитель
(`broadcast.parent_id IS NULL`, доставок нет) и per-bot дочерние рассылки
(`parent_id` = родитель), каждая со своим ботом и своими чатами сегмента.

Инварианты:
- родитель никогда не исполняется планировщиком (`has_children_exists`);
- статус родителя в БД становится терминальным, когда терминальны все дети
  (`refresh_parent_status`); до этого он остаётся `queued`;
- для отображения статус родителя агрегируется по детям в реальном времени
  (`aggregate_status`).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import literal, select
from sqlalchemy.orm import aliased

from app.db.models.broadcast import Broadcast, BroadcastStatus
from app.db.session import AsyncSessionLocal

# Статусы, в которых рассылка уже завершилась (ничего больше не произойдёт).
TERMINAL_STATUSES: frozenset[BroadcastStatus] = frozenset({
    BroadcastStatus.sent,
    BroadcastStatus.edited,
    BroadcastStatus.partially_failed,
    BroadcastStatus.failed,
    BroadcastStatus.cancelled,
    BroadcastStatus.deleted,
})
# Статусы, в которых доставка ещё идёт/предстоит.
ACTIVE_STATUSES: frozenset[BroadcastStatus] = frozenset({
    BroadcastStatus.queued,
    BroadcastStatus.sending,
})


def has_children_exists():
    """SQL-предикат «у рассылки есть дочерние» (коррелированный EXISTS)."""
    child = aliased(Broadcast)
    return select(literal(1)).where(child.parent_id == Broadcast.id).exists()


def aggregate_status(states) -> BroadcastStatus:
    """Свести статусы детей в один статус родителя.

    Принимает `BroadcastStatus` (или строки) — удобно и для ORM, и для
    ответов API. Пустой список — `draft` (родитель без детей не бывает).
    """
    normalized = {BroadcastStatus(s) for s in states}
    if not normalized:
        return BroadcastStatus.draft
    if normalized <= ACTIVE_STATUSES:
        return (
            BroadcastStatus.sending
            if BroadcastStatus.sending in normalized
            else BroadcastStatus.queued
        )
    if normalized & ACTIVE_STATUSES:
        return BroadcastStatus.sending
    if normalized <= {BroadcastStatus.sent, BroadcastStatus.edited}:
        return (
            BroadcastStatus.edited
            if BroadcastStatus.edited in normalized
            else BroadcastStatus.sent
        )
    if normalized == {BroadcastStatus.cancelled}:
        return BroadcastStatus.cancelled
    if normalized == {BroadcastStatus.deleted}:
        return BroadcastStatus.deleted
    if normalized == {BroadcastStatus.failed}:
        return BroadcastStatus.failed
    return BroadcastStatus.partially_failed


async def refresh_parent_status(parent_id: uuid.UUID) -> BroadcastStatus | None:
    """Пересчитать статус родителя по детям; писать только терминальный.

    Нетерминальные агрегаты (queued/sending) в БД не пишем сознательно:
    `queued` держит родителя вне reaper'а и вне логики «зависло sending»,
    а отображение агрегируется на чтении. Возвращает актуальный агрегат.
    """
    async with AsyncSessionLocal() as s:
        async with s.begin():
            children = (
                await s.execute(
                    select(Broadcast).where(Broadcast.parent_id == parent_id)
                )
            ).scalars().all()
            if not children:
                return None
            status = aggregate_status([c.status for c in children])
            if status not in TERMINAL_STATUSES:
                return status
            parent = (
                await s.execute(select(Broadcast).where(Broadcast.id == parent_id))
            ).scalar_one_or_none()
            if parent is None:
                return status
            parent.status = status
            if status in (
                BroadcastStatus.sent,
                BroadcastStatus.edited,
                BroadcastStatus.partially_failed,
            ) and parent.sent_at is None:
                parent.sent_at = datetime.now(tz=timezone.utc)
            return status
