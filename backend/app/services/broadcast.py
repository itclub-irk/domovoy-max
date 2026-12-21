"""Сервис рассылок (Module 3 из ТЗ).

Реализован MVP-набор: создание мгновенной рассылки в один чат
или во все известные чаты бота. Отложки (/schedule), редактирование
(/edit_message) и удаление (/del_message, /del_bc_message) — отдельные
будущие методы, модели уже готовы в БД.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from sqlalchemy import select, update

from app.db.models.broadcast import (
    Broadcast,
    BroadcastDelivery,
    BroadcastFormat,
    BroadcastKind,
    BroadcastStatus,
    DeliveryStatus,
)
from app.db.models.core import Chat
from app.db.session import AsyncSessionLocal
from app.services.broadcast_fanout import has_children_exists, refresh_parent_status

log = structlog.get_logger()


@dataclass
class BroadcastSummary:
    id: uuid.UUID
    kind: BroadcastKind
    status: BroadcastStatus
    targets_total: int
    delivered: int
    failed: int


class BroadcastService:
    """Тонкий слой над ORM. Не отправляет в MAX — это делает Executor."""

    async def create_and_queue(
        self,
        *,
        tenant_id: uuid.UUID,
        bot_id: uuid.UUID,
        author_external_id: int,
        kind: BroadcastKind,
        target_chat_uuids: list[uuid.UUID],
        text: str,
        format_: BroadcastFormat = BroadcastFormat.markdown,
        idempotency_key: uuid.UUID | None = None,
    ) -> Broadcast:
        """Создаёт Broadcast(status=queued) и pending-Delivery на каждый чат."""
        if not target_chat_uuids:
            raise ValueError("target_chat_uuids is empty")
        if not text or not text.strip():
            raise ValueError("text is empty")

        async with AsyncSessionLocal() as s:
            async with s.begin():
                if idempotency_key is not None:
                    existing = (
                        await s.execute(
                            select(Broadcast).where(
                                Broadcast.tenant_id == tenant_id,
                                Broadcast.idempotency_key == idempotency_key,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return existing

                # Pull external_chat_id для каждого UUID — для DeliveryStatus
                chats_rows = (
                    await s.execute(
                        select(Chat.id, Chat.external_chat_id).where(
                            Chat.id.in_(target_chat_uuids)
                        )
                    )
                ).all()
                chats_map = {row[0]: row[1] for row in chats_rows}
                missing = [c for c in target_chat_uuids if c not in chats_map]
                if missing:
                    raise ValueError(f"chat(s) not found in DB: {missing}")

                bc = Broadcast(
                    tenant_id=tenant_id,
                    author_id=None,  # автор-чел нашей админки. У внешних — null.
                    bot_id=bot_id,
                    kind=kind,
                    target_chat_ids=list(target_chat_uuids),
                    status=BroadcastStatus.queued,
                    text=text,
                    format=format_,
                    idempotency_key=idempotency_key,
                )
                s.add(bc)
                await s.flush()

                for chat_uuid, ext_id in chats_map.items():
                    s.add(
                        BroadcastDelivery(
                            broadcast_id=bc.id,
                            chat_id=chat_uuid,
                            external_chat_id=ext_id,
                            status=DeliveryStatus.pending,
                        )
                    )
                log.info(
                    "broadcast.queued",
                    broadcast_id=str(bc.id),
                    tenant_id=str(tenant_id),
                    kind=kind.value,
                    targets=len(target_chat_uuids),
                    author_ext_id=author_external_id,
                )
                return bc

    async def create_fanout(
        self,
        *,
        tenant_id: uuid.UUID,
        author_external_id: int,
        kind: BroadcastKind,
        targets_by_bot: dict[uuid.UUID, list[uuid.UUID]],
        text: str,
        format_: BroadcastFormat = BroadcastFormat.markdown,
        scheduled_at_utc: datetime | None = None,
        idempotency_key: uuid.UUID | None = None,
    ) -> Broadcast:
        """Fan-out: родитель + по дочерней рассылке на бота, одной транзакцией.

        Родитель доставок не имеет и планировщиком не исполняется; дети —
        обычные queued-рассылки со своим ботом и своими чатами сегмента.
        """
        if not targets_by_bot:
            raise ValueError("targets_by_bot is empty")
        if not text or not text.strip():
            raise ValueError("text is empty")
        all_chat_uuids = [cid for ids in targets_by_bot.values() for cid in ids]
        if not all_chat_uuids:
            raise ValueError("target_chat_uuids is empty")

        async with AsyncSessionLocal() as s:
            async with s.begin():
                if idempotency_key is not None:
                    existing = (
                        await s.execute(
                            select(Broadcast).where(
                                Broadcast.tenant_id == tenant_id,
                                Broadcast.idempotency_key == idempotency_key,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        return existing

                chats_rows = (
                    await s.execute(
                        select(Chat.id, Chat.external_chat_id).where(
                            Chat.id.in_(all_chat_uuids)
                        )
                    )
                ).all()
                chats_map = {row[0]: row[1] for row in chats_rows}
                missing = [c for c in all_chat_uuids if c not in chats_map]
                if missing:
                    raise ValueError(f"chat(s) not found in DB: {missing}")

                parent_bot_id = next(iter(targets_by_bot))
                parent = Broadcast(
                    tenant_id=tenant_id,
                    author_id=None,
                    bot_id=parent_bot_id,
                    kind=kind,
                    target_chat_ids=list(all_chat_uuids),
                    status=BroadcastStatus.queued,
                    text=text,
                    format=format_,
                    scheduled_at=scheduled_at_utc,
                    idempotency_key=idempotency_key,
                )
                s.add(parent)
                await s.flush()

                for bot_id, chat_uuids in targets_by_bot.items():
                    child = Broadcast(
                        tenant_id=tenant_id,
                        author_id=None,
                        bot_id=bot_id,
                        parent_id=parent.id,
                        kind=kind,
                        target_chat_ids=list(chat_uuids),
                        status=BroadcastStatus.queued,
                        text=text,
                        format=format_,
                        scheduled_at=scheduled_at_utc,
                    )
                    s.add(child)
                    await s.flush()
                    for chat_uuid in chat_uuids:
                        s.add(
                            BroadcastDelivery(
                                broadcast_id=child.id,
                                chat_id=chat_uuid,
                                external_chat_id=chats_map[chat_uuid],
                                status=DeliveryStatus.pending,
                            )
                        )
                log.info(
                    "broadcast.fanout_queued",
                    broadcast_id=str(parent.id),
                    tenant_id=str(tenant_id),
                    bots=len(targets_by_bot),
                    targets=len(all_chat_uuids),
                    author_ext_id=author_external_id,
                )
                return parent

    async def list_chats_for_bot(
        self,
        *,
        tenant_id: uuid.UUID,
        bot_id: uuid.UUID,
        broadcastable_only: bool = False,
    ) -> list[tuple[uuid.UUID, int, str | None, str]]:
        """(chat_uuid, external_chat_id, title, chat_type).

        broadcastable_only=True — только законные цели массовой рассылки:
        одобренные (status='active') групповые чаты. Личные диалоги жителей и
        неодобренные чаты исключаются. Для диагностических списков — False.
        """
        async with AsyncSessionLocal() as s:
            q = select(
                Chat.id, Chat.external_chat_id, Chat.title, Chat.chat_type
            ).where(
                Chat.tenant_id == tenant_id,
                Chat.bot_id == bot_id,
                Chat.is_active.is_(True),
            )
            if broadcastable_only:
                q = q.where(Chat.status == "active", Chat.chat_type != "dialog")
            rows = (await s.execute(q)).all()
        return [(r[0], r[1], r[2], r[3]) for r in rows]

    async def chat_by_external_id(
        self, *, bot_id: uuid.UUID, external_chat_id: int
    ) -> uuid.UUID | None:
        async with AsyncSessionLocal() as s:
            row = (
                await s.execute(
                    select(Chat.id).where(
                        Chat.bot_id == bot_id,
                        Chat.external_chat_id == external_chat_id,
                    )
                )
            ).first()
        return row[0] if row else None

    async def schedule(
        self,
        *,
        tenant_id: uuid.UUID,
        bot_id: uuid.UUID,
        author_external_id: int,
        kind: BroadcastKind,
        target_chat_uuids: list[uuid.UUID],
        text: str,
        scheduled_at_utc: datetime,
        format_: BroadcastFormat = BroadcastFormat.markdown,
    ) -> Broadcast:
        """Создать запланированную рассылку. scheduled_at — обязательно в UTC."""
        if scheduled_at_utc.tzinfo is None:
            raise ValueError("scheduled_at_utc must be timezone-aware (UTC)")
        bc = await self.create_and_queue(
            tenant_id=tenant_id, bot_id=bot_id,
            author_external_id=author_external_id,
            kind=kind, target_chat_uuids=target_chat_uuids,
            text=text, format_=format_,
        )
        async with AsyncSessionLocal() as s:
            async with s.begin():
                row = (
                    await s.execute(
                        select(Broadcast).where(Broadcast.id == bc.id)
                    )
                ).scalar_one()
                row.scheduled_at = scheduled_at_utc
        log.info(
            "broadcast.scheduled",
            broadcast_id=str(bc.id), scheduled_at=scheduled_at_utc.isoformat(),
        )
        return bc

    async def cancel(self, broadcast_id: uuid.UUID) -> bool:
        """Отменить рассылку; у fan-out родителя — и всех queued-детей.

        Возвращает True, если отменено хотя бы что-то (уже ушедшие в работу
        рассылки не трогаем).
        """
        parent_to_refresh: uuid.UUID | None = None
        async with AsyncSessionLocal() as s:
            async with s.begin():
                row = (
                    await s.execute(
                        select(Broadcast).where(Broadcast.id == broadcast_id)
                    )
                ).scalar_one_or_none()
                if row is None:
                    return False
                targets = [row]
                if row.parent_id is None:
                    children = (
                        await s.execute(
                            select(Broadcast).where(Broadcast.parent_id == row.id)
                        )
                    ).scalars().all()
                    if children:
                        targets.extend(children)
                        parent_to_refresh = row.id
                now = datetime.now(tz=timezone.utc)
                cancelled = 0
                for target in targets:
                    if target.status != BroadcastStatus.queued:
                        continue
                    target.status = BroadcastStatus.cancelled
                    target.cancelled_at = now
                    cancelled += 1
                if cancelled == 0:
                    return False
        if parent_to_refresh is not None:
            await refresh_parent_status(parent_to_refresh)
        log.info("broadcast.cancelled", broadcast_id=str(broadcast_id), cancelled=cancelled)
        return True

    async def list_scheduled(self, *, tenant_id: uuid.UUID) -> list[Broadcast]:
        async with AsyncSessionLocal() as s:
            rows = (
                await s.execute(
                    select(Broadcast).where(
                        Broadcast.tenant_id == tenant_id,
                        Broadcast.status == BroadcastStatus.queued,
                        Broadcast.scheduled_at.is_not(None),
                    ).order_by(Broadcast.scheduled_at.asc())
                )
            ).scalars().all()
        return list(rows)

    async def find_by_short_id(
        self, *, tenant_id: uuid.UUID, short_id: str
    ) -> Broadcast | None:
        """Резолв `id` рассылки по короткому префиксу (первые 8 hex-символов).

        Удобно для чат-команд: пользователь вводит первый кусок UUID,
        мы находим уникальную запись в рамках тенанта.
        """
        short_id = short_id.strip().lower()
        if not short_id:
            return None
        async with AsyncSessionLocal() as s:
            rows = (
                await s.execute(
                    select(Broadcast).where(
                        Broadcast.tenant_id == tenant_id,
                    )
                )
            ).scalars().all()
        matches = [r for r in rows if str(r.id).startswith(short_id)]
        if len(matches) == 1:
            return matches[0]
        return None

    async def has_children(self, broadcast_id: uuid.UUID) -> bool:
        """Fan-out родитель? У него доставок нет — править надо детей."""
        async with AsyncSessionLocal() as s:
            child_id = (
                await s.execute(
                    select(Broadcast.id).where(
                        Broadcast.parent_id == broadcast_id
                    ).limit(1)
                )
            ).scalar_one_or_none()
        return child_id is not None

    async def get_deliveries(
        self, broadcast_id: uuid.UUID
    ) -> list[BroadcastDelivery]:
        async with AsyncSessionLocal() as s:
            rows = (
                await s.execute(
                    select(BroadcastDelivery).where(
                        BroadcastDelivery.broadcast_id == broadcast_id
                    )
                )
            ).scalars().all()
        return list(rows)

    async def summary(self, broadcast_id: uuid.UUID) -> BroadcastSummary:
        async with AsyncSessionLocal() as s:
            bc = (
                await s.execute(
                    select(Broadcast).where(Broadcast.id == broadcast_id)
                )
            ).scalar_one()
            deliveries = (
                await s.execute(
                    select(BroadcastDelivery).where(
                        BroadcastDelivery.broadcast_id == broadcast_id
                    )
                )
            ).scalars().all()
        delivered = sum(1 for d in deliveries if d.status == DeliveryStatus.sent)
        failed = sum(1 for d in deliveries if d.status == DeliveryStatus.failed)
        return BroadcastSummary(
            id=bc.id, kind=bc.kind, status=bc.status,
            targets_total=len(deliveries), delivered=delivered, failed=failed,
        )


class BroadcastEditor:
    """Edit/delete уже отправленных Broadcast'ов через MAX API."""

    def __init__(self, *, bot, rps: int):
        self.bot = bot
        self._min_interval = 1.0 / max(rps, 1)
        self._lock = asyncio.Lock()
        self._last_call = 0.0

    async def _throttle(self) -> None:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            wait = self._last_call + self._min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = asyncio.get_running_loop().time()

    async def edit_text(
        self,
        broadcast_id: uuid.UUID,
        new_text: str,
        *,
        on_delivery=None,
    ) -> BroadcastSummary:
        """Редактирует текст всех уже отправленных сообщений рассылки.

        Идёт по deliveries со status in (sent, edited) и external_message_id is not null.
        `on_delivery(ok, error, external_chat_id)` — опциональный колбэк прогресса
        для фоновых job'ов (вызывается после каждой доставки).
        """
        if not new_text or not new_text.strip():
            raise ValueError("new_text is empty")

        async with AsyncSessionLocal() as s:
            async with s.begin():
                bc = (
                    await s.execute(
                        select(Broadcast).where(Broadcast.id == broadcast_id)
                    )
                ).scalar_one_or_none()
                if bc is None:
                    raise ValueError(f"broadcast {broadcast_id} not found")
                if bc.status in (BroadcastStatus.deleted, BroadcastStatus.cancelled, BroadcastStatus.draft):
                    raise ValueError(f"cannot edit broadcast in status {bc.status.value}")
                bc.text = new_text
                bc.status = BroadcastStatus.edited

            # читаем deliveries отдельной транзакцией
        deliveries = await BroadcastService().get_deliveries(broadcast_id)
        targets = [
            d for d in deliveries
            if d.external_message_id and d.status in (DeliveryStatus.sent, DeliveryStatus.edited)
        ]

        async def edit_one(d: BroadcastDelivery) -> None:
            await self._throttle()
            err: str | None = None
            try:
                await self.bot.edit_message(message_id=d.external_message_id, text=new_text)
            except Exception as exc:
                err = str(exc)
            async with AsyncSessionLocal() as s:
                async with s.begin():
                    row = (await s.execute(
                        select(BroadcastDelivery).where(BroadcastDelivery.id == d.id)
                    )).scalar_one()
                    if err is None:
                        row.status = DeliveryStatus.edited
                        row.error = None
                    else:
                        row.error = err[:1000]
            if on_delivery is not None:
                await on_delivery(err is None, err, d.external_chat_id)

        await asyncio.gather(*(edit_one(d) for d in targets), return_exceptions=False)
        log.info(
            "broadcast.edited",
            broadcast_id=str(broadcast_id),
            targets=len(targets),
        )
        return await BroadcastService().summary(broadcast_id)

    async def delete_one_delivery(self, delivery_id: uuid.UUID) -> bool:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                d = (await s.execute(
                    select(BroadcastDelivery).where(BroadcastDelivery.id == delivery_id)
                )).scalar_one_or_none()
                if d is None or not d.external_message_id:
                    return False
                mid = d.external_message_id
        await self._throttle()
        try:
            await self.bot.delete_message(message_id=mid)
        except Exception as exc:
            log.warning("broadcast.delete_one.failed", delivery_id=str(delivery_id), error=str(exc))
            return False
        async with AsyncSessionLocal() as s:
            async with s.begin():
                row = (await s.execute(
                    select(BroadcastDelivery).where(BroadcastDelivery.id == delivery_id)
                )).scalar_one()
                row.status = DeliveryStatus.deleted
        log.info("broadcast.delete_one.ok", delivery_id=str(delivery_id))
        return True

    async def delete_all(self, broadcast_id: uuid.UUID, *, on_delivery=None) -> BroadcastSummary:
        deliveries = await BroadcastService().get_deliveries(broadcast_id)
        targets = [
            d for d in deliveries
            if d.external_message_id and d.status in (DeliveryStatus.sent, DeliveryStatus.edited)
        ]

        async def delete_one(d: BroadcastDelivery) -> None:
            await self._throttle()
            ok = False
            err: str | None = None
            try:
                await self.bot.delete_message(message_id=d.external_message_id)
                ok = True
            except Exception as exc:
                err = str(exc)
            async with AsyncSessionLocal() as s:
                async with s.begin():
                    row = (await s.execute(
                        select(BroadcastDelivery).where(BroadcastDelivery.id == d.id)
                    )).scalar_one()
                    if ok:
                        row.status = DeliveryStatus.deleted
                        row.error = None
                    else:
                        row.error = (err or "")[:1000]
            if on_delivery is not None:
                await on_delivery(ok, err, d.external_chat_id)

        await asyncio.gather(*(delete_one(d) for d in targets), return_exceptions=False)

        async with AsyncSessionLocal() as s:
            async with s.begin():
                bc = (await s.execute(
                    select(Broadcast).where(Broadcast.id == broadcast_id)
                )).scalar_one()
                bc.status = BroadcastStatus.deleted
                bc.deleted_at = datetime.now(tz=timezone.utc)
        log.info("broadcast.delete_all.done", broadcast_id=str(broadcast_id), targets=len(targets))
        return await BroadcastService().summary(broadcast_id)


class BroadcastExecutor:
    """Гоняет Broadcast через MAX API с rate-limit.

    Использует asyncio.Semaphore для ограничения параллелизма + token-bucket
    через простой sleep между батчами. Для пилота этого достаточно;
    для прода с большими рассылками — заменим на dramatiq+worker.
    """

    def __init__(self, *, bot, rps: int):
        self.bot = bot
        # 1/rps секунд между запусками задач
        self._min_interval = 1.0 / max(rps, 1)
        self._lock = asyncio.Lock()
        self._last_call = 0.0

    async def _throttle(self) -> None:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            wait = self._last_call + self._min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = asyncio.get_running_loop().time()

    async def execute(self, broadcast_id: uuid.UUID) -> BroadcastSummary:
        async with AsyncSessionLocal() as s:
            # Атомарный захват: queued → sending одним UPDATE. Read-then-commit
            # здесь гонку не закрывает — несколько планировщиков в одном процессе
            # успевают прочитать queued до первого коммита и шлют дубли.
            claimed = (
                await s.execute(
                    update(Broadcast)
                    .where(
                        Broadcast.id == broadcast_id,
                        Broadcast.status == BroadcastStatus.queued,
                        # Родитель fan-out'а доставок не имеет — его исполнять
                        # нельзя (детей подберут планировщики их ботов).
                        ~has_children_exists(),
                    )
                    .values(status=BroadcastStatus.sending)
                    .returning(Broadcast.id)
                )
            ).scalar_one_or_none()
            if claimed is None:
                log.warning(
                    "broadcast.skip_execute_not_claimed", broadcast_id=str(broadcast_id)
                )
                await s.rollback()
                return await BroadcastService().summary(broadcast_id)
            await s.commit()

            bc = (
                await s.execute(
                    select(Broadcast).where(Broadcast.id == broadcast_id)
                )
            ).scalar_one()
            deliveries = (
                await s.execute(
                    select(BroadcastDelivery).where(
                        BroadcastDelivery.broadcast_id == broadcast_id,
                        BroadcastDelivery.status == DeliveryStatus.pending,
                    )
                )
            ).scalars().all()

        log.info(
            "broadcast.execute.start",
            broadcast_id=str(broadcast_id),
            deliveries=len(deliveries),
        )

        async def deliver_one(delivery_id: uuid.UUID, external_chat_id: int) -> None:
            await self._throttle()
            err: str | None = None
            ext_msg_id: str | None = None
            try:
                msg = await self.bot.send_message(
                    chat_id=external_chat_id, text=bc.text
                )
                ext_msg_id = getattr(getattr(msg, "body", None), "mid", None) or \
                             getattr(msg, "id", None)
            except Exception as exc:
                err = str(exc)

            async with AsyncSessionLocal() as s:
                async with s.begin():
                    row = (
                        await s.execute(
                            select(BroadcastDelivery).where(
                                BroadcastDelivery.id == delivery_id
                            )
                        )
                    ).scalar_one()
                    row.attempts = (row.attempts or 0) + 1
                    if err is None:
                        row.status = DeliveryStatus.sent
                        row.external_message_id = ext_msg_id
                        row.sent_at = datetime.now(tz=timezone.utc)
                        row.error = None
                    else:
                        row.status = DeliveryStatus.failed
                        row.error = err[:1000]

        await asyncio.gather(
            *(deliver_one(d.id, d.external_chat_id) for d in deliveries),
            return_exceptions=False,
        )

        # Финальный статус Broadcast
        summary = await BroadcastService().summary(broadcast_id)
        parent_id = None
        async with AsyncSessionLocal() as s:
            async with s.begin():
                bc = (
                    await s.execute(
                        select(Broadcast).where(Broadcast.id == broadcast_id)
                    )
                ).scalar_one()
                parent_id = bc.parent_id
                if summary.failed == 0 and summary.delivered == summary.targets_total:
                    bc.status = BroadcastStatus.sent
                elif summary.delivered == 0:
                    bc.status = BroadcastStatus.failed
                else:
                    bc.status = BroadcastStatus.partially_failed
                bc.sent_at = datetime.now(tz=timezone.utc)
        if parent_id is not None:
            await refresh_parent_status(parent_id)
        log.info(
            "broadcast.execute.done",
            broadcast_id=str(broadcast_id),
            status=summary.status.value,
            delivered=summary.delivered,
            failed=summary.failed,
        )
        # Перечитываем summary с актуальным status
        return await BroadcastService().summary(broadcast_id)
