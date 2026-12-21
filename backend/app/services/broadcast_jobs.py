"""Фоновые задачи правки/отзыва уже разосланных рассылок.

Синхронный обход доставок внутри HTTP-запроса не масштабируется: на тысячах
чатов edit/delete сообщений при 25 rps идут минутами и запрос падает по
таймауту. Здесь тот же паттерн, что в `members_removal`:

- job-метаданные (прогресс, ошибки) лежат в Redis с TTL 24 ч;
- работу делает asyncio-task, задачи держим в `_TASKS` от GC;
- `start_job` возвращает job_id сразу, статус читается GET-эндпоинтом;
- повторный запуск, пока job по этой рассылке ещё идёт, возвращает тот же
  job (in-process защита от двойной правки/двойного удаления).

Fan-out родитель обрабатывается вместе с детьми: у детей свои боты, поэтому
на каждого бота заводится свой клиент MAX и свой throttle-editor.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select

from app.config import settings
from app.crypto import decrypt
from app.db.models.broadcast import (
    Broadcast,
    BroadcastDelivery,
    BroadcastStatus,
    DeliveryStatus,
)
from app.db.models.core import Bot
from app.db.session import AsyncSessionLocal
from app.services.audit_service import write_audit_autocommit
from app.services.broadcast import BroadcastEditor
from app.services.broadcast_fanout import refresh_parent_status
from app.services.job_heartbeat import heartbeat
from app.services.max_factory import make_max_bot

log = logging.getLogger(__name__)

JOB_TTL_SECONDS = 24 * 3600
MAX_STORED_ERRORS = 50
PROGRESS_SAVE_EVERY = 10

ACTIONS = ("edit", "revoke")
# Правка уже отозванной/отменённой/неотправленной рассылки бессмысленна.
_EDIT_BLOCKED = (
    BroadcastStatus.deleted,
    BroadcastStatus.cancelled,
    BroadcastStatus.draft,
)

# Ссылки на фоновые задачи, чтобы GC не снял их до завершения.
_TASKS: set[asyncio.Task] = set()
# (tenant_id, broadcast_id) → job_id: не даём параллельно править/удалять
# одну и ту же рассылку в рамках процесса.
_ACTIVE: dict[tuple[uuid.UUID, uuid.UUID], uuid.UUID] = {}


def _job_key(tenant_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return f"broadcast:editjob:{tenant_id}:{job_id}"


async def _new_redis() -> Redis:
    return Redis.from_url(settings.redis_url)


async def _save_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID, meta: dict) -> None:
    await redis.set(
        _job_key(tenant_id, job_id),
        json.dumps(meta, ensure_ascii=False),
        ex=JOB_TTL_SECONDS,
    )


async def _load_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    raw = await redis.get(_job_key(tenant_id, job_id))
    if raw is None:
        return None
    return json.loads(raw)


async def _delivery_counts(session, broadcast_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Сколько сообщений реально можно править/удалить по каждой рассылке."""
    if not broadcast_ids:
        return {}
    rows = (
        await session.execute(
            select(BroadcastDelivery.broadcast_id, func.count())
            .where(
                BroadcastDelivery.broadcast_id.in_(broadcast_ids),
                BroadcastDelivery.external_message_id.is_not(None),
                BroadcastDelivery.status.in_(
                    (DeliveryStatus.sent, DeliveryStatus.edited)
                ),
            )
            .group_by(BroadcastDelivery.broadcast_id)
        )
    ).all()
    return {row[0]: int(row[1]) for row in rows}


async def start_job(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    broadcast_id: uuid.UUID,
    action: str,
    new_text: str | None = None,
) -> dict:
    """Валидация, job-метаданные в Redis и запуск фоновой задачи."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action}")
    if action == "edit" and (not new_text or not new_text.strip()):
        raise ValueError("new_text is empty")

    async with AsyncSessionLocal() as s:
        root = (
            await s.execute(
                select(Broadcast).where(
                    Broadcast.id == broadcast_id,
                    Broadcast.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if root is None:
            raise LookupError("Broadcast not found")
        children = (
            await s.execute(
                select(Broadcast).where(Broadcast.parent_id == root.id)
            )
        ).scalars().all()
        targets = [root, *children]
        if action == "edit":
            for target in targets:
                if target.status in _EDIT_BLOCKED:
                    raise ValueError(
                        f"cannot edit broadcast in status {target.status.value}"
                    )
        counts = await _delivery_counts(s, [t.id for t in targets])

    active_key = (tenant_id, root.id)
    running_id = _ACTIVE.get(active_key)
    if running_id is not None:
        running = await get_job(tenant_id=tenant_id, job_id=running_id)
        if running is not None:
            running["reused"] = True
            return running
        _ACTIVE.pop(active_key, None)

    job_id = uuid.uuid4()
    targets_by_broadcast = {str(t.id): counts.get(t.id, 0) for t in targets}
    meta: dict[str, Any] = {
        "job_id": str(job_id),
        "action": action,
        "broadcast_id": str(root.id),
        "status": "running",
        "broadcasts_total": len(targets),
        "deliveries_total": sum(counts.values()),
        "targets_by_broadcast": targets_by_broadcast,
        "processed": 0,
        "edited": 0,
        "deleted": 0,
        "failed": 0,
        "errors": [],
        "text_preview": (new_text or root.text or "")[:160],
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
    }
    redis = await _new_redis()
    try:
        await _save_job(redis, tenant_id, job_id, meta)
    finally:
        await redis.aclose()

    task = asyncio.create_task(
        _run_job(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            job_id=job_id,
            root_id=root.id,
            broadcast_ids=[t.id for t in targets],
            action=action,
            new_text=new_text,
        )
    )
    _TASKS.add(task)

    def _on_done(finished: asyncio.Task) -> None:
        _TASKS.discard(finished)
        _ACTIVE.pop(active_key, None)

    _ACTIVE[active_key] = job_id
    task.add_done_callback(_on_done)
    return dict(meta)


async def get_job(*, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    redis = await _new_redis()
    try:
        return await _load_job(redis, tenant_id, job_id)
    finally:
        await redis.aclose()


async def _run_job(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    job_id: uuid.UUID,
    root_id: uuid.UUID,
    broadcast_ids: list[uuid.UUID],
    action: str,
    new_text: str | None,
) -> None:
    redis = await _new_redis()
    meta: dict[str, Any] = (await _load_job(redis, tenant_id, job_id)) or {}
    hb = heartbeat(
        tenant_id=tenant_id,
        kind="broadcast_edit",
        job_id=job_id,
        lock_token=None,
        meta_key=_job_key(tenant_id, job_id),
        redis=redis,
    )
    await hb.start()
    targets_by_broadcast = {
        uuid.UUID(k): int(v)
        for k, v in (meta.get("targets_by_broadcast") or {}).items()
    }
    clients: dict[uuid.UUID, Any] = {}
    editors: dict[uuid.UUID, BroadcastEditor] = {}
    processed = edited = deleted = failed = 0
    errors: list[dict] = []

    async def on_delivery(ok: bool, error: str | None, external_chat_id: int) -> None:
        nonlocal processed, edited, deleted, failed
        processed += 1
        if ok:
            if action == "edit":
                edited += 1
            else:
                deleted += 1
        else:
            failed += 1
            if len(errors) < MAX_STORED_ERRORS:
                errors.append({"chat": external_chat_id, "error": (error or "")[:200]})
        if processed % PROGRESS_SAVE_EVERY == 0:
            meta.update(
                processed=processed,
                edited=edited,
                deleted=deleted,
                failed=failed,
                errors=errors,
            )
            await _save_job(redis, tenant_id, job_id, meta)

    try:
        async with AsyncSessionLocal() as s:
            rows = (
                await s.execute(
                    select(Broadcast).where(Broadcast.id.in_(broadcast_ids))
                )
            ).scalars().all()
            bot_ids = {row.bot_id for row in rows}
            bots = (
                await s.execute(
                    select(Bot).where(
                        Bot.id.in_(bot_ids), Bot.tenant_id == tenant_id
                    )
                )
            ).scalars().all()
        tokens = {b.id: decrypt(b.token_encrypted) for b in bots if b.token_encrypted}

        for bc in rows:
            token = tokens.get(bc.bot_id)
            if token is None:
                missing = targets_by_broadcast.get(bc.id, 0)
                processed += missing
                failed += missing
                if len(errors) < MAX_STORED_ERRORS:
                    errors.append({
                        "broadcast": str(bc.id),
                        "error": "нет активного токена бота",
                    })
                continue
            editor = editors.get(bc.bot_id)
            if editor is None:
                client = clients.get(bc.bot_id)
                if client is None:
                    client = make_max_bot(token)
                    clients[bc.bot_id] = client
                editor = BroadcastEditor(bot=client, rps=settings.max_api_rps)
                editors[bc.bot_id] = editor

            if action == "edit":
                call = editor.edit_text(bc.id, new_text or "", on_delivery=on_delivery)
            else:
                call = editor.delete_all(bc.id, on_delivery=on_delivery)
            try:
                await call
            except ValueError as exc:
                # Рассылку отменили/удалили между start и запуском job'а —
                # остальные цели всё равно обрабатываем.
                missing = targets_by_broadcast.get(bc.id, 0)
                processed += missing
                failed += missing
                if len(errors) < MAX_STORED_ERRORS:
                    errors.append({"broadcast": str(bc.id), "error": str(exc)[:200]})

        meta.update(
            status="done",
            processed=processed,
            edited=edited,
            deleted=deleted,
            failed=failed,
            errors=errors,
            finished_at=datetime.now(tz=timezone.utc).isoformat(),
        )
        await _save_job(redis, tenant_id, job_id, meta)

        # Родитель fan-out'а получает терминальный статус по детям.
        try:
            await refresh_parent_status(root_id)
        except Exception:  # noqa: BLE001 - статус агрегата не должен валить job
            log.exception(
                "broadcast.editjob.refresh_parent_failed",
                tenant_id=str(tenant_id), root_id=str(root_id),
            )

        await write_audit_autocommit(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=f"broadcast.{action}",
            target_type="broadcast",
            target_id=str(root_id),
            payload={
                "job_id": str(job_id),
                "broadcasts_total": meta.get("broadcasts_total"),
                "deliveries_total": meta.get("deliveries_total"),
                "processed": processed,
                "failed": failed,
                "text_preview": meta.get("text_preview"),
            },
        )
        log.info(
            "broadcast.editjob.done",
            tenant_id=str(tenant_id),
            job_id=str(job_id),
            action=action,
            processed=processed,
            failed=failed,
        )
    except Exception as exc:  # noqa: BLE001 - job обязан закрыться статусом
        log.exception(
            "broadcast.editjob.failed", tenant_id=str(tenant_id), job_id=str(job_id)
        )
        meta.update(
            status="failed",
            processed=processed,
            edited=edited,
            deleted=deleted,
            failed=failed,
            errors=errors,
            error=str(exc),
            finished_at=datetime.now(tz=timezone.utc).isoformat(),
        )
        await _save_job(redis, tenant_id, job_id, meta)
    finally:
        await hb.stop()
        for client in clients.values():
            try:
                await client.close_session()
            except Exception:
                pass
        await redis.aclose()
