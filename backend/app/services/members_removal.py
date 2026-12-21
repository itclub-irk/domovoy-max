"""Массовое удаление участников из чатов по списку ID.

Ручной антискам-инструмент оператора поверх автодетектора — удалить список
пользователей из всех активных чатов тенанта / сегмента (гео/группы/название)
/ явно выбранных чатов. Каждый чат обслуживается своим ботом (kick его
токеном). `block=True` — ban (запрет возврата); не снимается через MAX API.

Задача длительная (тысячи пар чат×пользователь) — выполняется фоновым
asyncio-task'ом, прогресс складывается в Redis (job живёт 24 ч) и читается
GET-эндпоинтом статуса.
"""

from __future__ import annotations

import asyncio
import json
import structlog
import uuid
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select

from app.config import settings
from app.crypto import decrypt
from app.db.models.core import Bot, BotStatus, Chat
from app.db.session import AsyncSessionLocal
from app.services import job_lock
from app.services.audit_service import write_audit_autocommit
from app.services.job_heartbeat import heartbeat
from app.services.max_factory import make_max_bot

log = structlog.get_logger()

KIND = "members_remove"
JOB_TTL_SECONDS = 24 * 3600
# Защита от запуска «на сутки»: пары чат×пользователь сверх лимита требуют
# сузить сегмент или список.
MAX_PAIRS = 5000
MAX_STORED_ERRORS = 50

# Ссылки на фоновые задачи, чтобы GC не снял их до завершения
_TASKS: set[asyncio.Task] = set()


def _job_key(tenant_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return f"region:removejob:{tenant_id}:{job_id}"


async def _new_redis() -> Redis:
    return Redis.from_url(settings.redis_url)


async def _save_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID, meta: dict) -> None:
    await redis.set(_job_key(tenant_id, job_id), json.dumps(meta, ensure_ascii=False), ex=JOB_TTL_SECONDS)


async def _load_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    raw = await redis.get(_job_key(tenant_id, job_id))
    if raw is None:
        return None
    return json.loads(raw)


async def resolve_target_chats(session, *, tenant_id: uuid.UUID, target: dict) -> list[Chat]:
    """Целевые чаты: все активные одобренные групповые чаты тенанта + фильтры.

    В отличие от рассылок — не per-bot: удаление идёт токеном бота каждого чата.
    """
    from app.db.models.region import ChatGroupLink

    kind = target.get("kind", "all_active")
    q = select(Chat).where(
        Chat.tenant_id == tenant_id,
        Chat.is_active.is_(True),
        Chat.status == "active",
        Chat.chat_type != "dialog",
    )
    if kind == "chat_ids":
        ids = target.get("chat_ids") or []
        q = q.where(Chat.id.in_(ids))
    elif kind == "segment":
        seg = target.get("segment") or {}
        if seg.get("geo_city"):
            q = q.where(Chat.geo_city == seg["geo_city"])
        if seg.get("geo_municipality"):
            q = q.where(Chat.geo_municipality == seg["geo_municipality"])
        if seg.get("geo_district"):
            q = q.where(Chat.geo_district == seg["geo_district"])
        if seg.get("geo_uk_name"):
            q = q.where(Chat.geo_uk_name == seg["geo_uk_name"])
        if seg.get("title_query"):
            q = q.where(Chat.title.ilike(f"%{seg['title_query']}%"))
        if seg.get("group_ids"):
            q = q.where(
                Chat.id.in_(
                    select(ChatGroupLink.chat_id).where(
                        ChatGroupLink.group_id.in_(seg["group_ids"])
                    )
                )
            )
    rows = (await session.execute(q.order_by(Chat.title))).scalars().all()
    return list(rows)


async def start_removal(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    user_ids: list[int],
    block: bool,
    target: dict,
) -> dict:
    """Валидация, создание job'а в Redis и запуск фоновой задачи.

    Параллельный запуск того же вида операции по тенанту запрещён:
    лок в Redis снимается в ``_run_removal`` (в finally), а если job не
    удалось создать — сразу здесь. Занятый лок — ``job_lock.JobLockBusy``.
    """
    lock_token = await job_lock.acquire_or_raise(tenant_id=tenant_id, kind=KIND)
    try:
        async with AsyncSessionLocal() as s:
            chats = await resolve_target_chats(s, tenant_id=tenant_id, target=target)

        pairs = len(chats) * len(user_ids)
        if not chats:
            raise ValueError("Нет целевых чатов под выбранный сегмент")
        if pairs > MAX_PAIRS:
            raise ValueError(
                f"Слишком много операций: {pairs} чат×пользователь (лимит {MAX_PAIRS}). "
                "Сузьте сегмент или сократите список пользователей."
            )

        job_id = uuid.uuid4()
        meta = {
            "status": "running",
            "user_ids": user_ids,
            "block": block,
            "chats_total": len(chats),
            "total_pairs": pairs,
            "processed": 0,
            "kicked": 0,
            "failed": 0,
            "errors": [],
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
        }
        redis = await _new_redis()
        try:
            await _save_job(redis, tenant_id, job_id, meta)
        finally:
            await redis.aclose()

        task = asyncio.create_task(
            _run_removal(
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                job_id=job_id,
                user_ids=user_ids,
                block=block,
                chats=chats,
                lock_token=lock_token,
            )
        )
    except BaseException:
        await job_lock.release(tenant_id=tenant_id, kind=KIND, token=lock_token)
        raise

    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)

    return {"job_id": job_id, "total_pairs": pairs, "chats_total": len(chats)}


async def get_removal_job(*, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    redis = await _new_redis()
    try:
        return await _load_job(redis, tenant_id, job_id)
    finally:
        await redis.aclose()


async def _run_removal(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    job_id: uuid.UUID,
    user_ids: list[int],
    block: bool,
    chats: list[Chat],
    lock_token: str,
) -> None:
    redis = await _new_redis()
    meta: dict[str, Any] = (await _load_job(redis, tenant_id, job_id)) or {}
    hb = heartbeat(
        tenant_id=tenant_id,
        kind=KIND,
        job_id=job_id,
        lock_token=lock_token,
        meta_key=_job_key(tenant_id, job_id),
        redis=redis,
    )
    await hb.start()
    clients: dict[uuid.UUID, Any] = {}
    interval = 1.0 / max(settings.max_api_rps, 1)

    processed = kicked = failed = 0
    errors: list[dict] = []

    try:
        async with AsyncSessionLocal() as s:
            bots = (await s.execute(select(Bot).where(
                Bot.tenant_id == tenant_id, Bot.status == BotStatus.active
            ))).scalars().all()
        tokens = {b.id: decrypt(b.token_encrypted) for b in bots if b.token_encrypted}

        for chat in chats:
            token = tokens.get(chat.bot_id)
            if token is None:
                for uid in user_ids:
                    processed += 1
                    failed += 1
                if len(errors) < MAX_STORED_ERRORS:
                    errors.append({
                        "chat": chat.external_chat_id,
                        "error": "нет активного токена бота",
                    })
                continue

            client = clients.get(chat.bot_id)
            if client is None:
                client = make_max_bot(token)
                clients[chat.bot_id] = client

            for uid in user_ids:
                await asyncio.sleep(interval)
                try:
                    await client.kick_chat_member(chat.external_chat_id, uid, block=block)
                    kicked += 1
                except Exception as exc:
                    failed += 1
                    if len(errors) < MAX_STORED_ERRORS:
                        errors.append({
                            "chat": chat.external_chat_id,
                            "user": uid,
                            "error": str(exc)[:200],
                        })
                processed += 1
                if processed % 10 == 0:
                    meta.update(processed=processed, kicked=kicked, failed=failed, errors=errors)
                    await _save_job(redis, tenant_id, job_id, meta)

        meta.update(
            status="done",
            processed=processed,
            kicked=kicked,
            failed=failed,
            errors=errors,
            finished_at=datetime.now(tz=timezone.utc).isoformat(),
        )
        await _save_job(redis, tenant_id, job_id, meta)

        await write_audit_autocommit(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action="members.remove",
            target_type="external_user",
            target_id=None,
            payload={
                "user_ids": user_ids,
                "block": block,
                "chats_total": len(chats),
                "kicked": kicked,
                "failed": failed,
                "job_id": str(job_id),
            },
        )
        log.info("members.remove.done", tenant_id=str(tenant_id), job_id=str(job_id),
                 kicked=kicked, failed=failed)
    except Exception as exc:
        log.exception("members.remove.failed", tenant_id=str(tenant_id), job_id=str(job_id))
        meta.update(
            status="failed",
            processed=processed,
            kicked=kicked,
            failed=failed,
            errors=errors,
            error=str(exc),
            finished_at=datetime.now(tz=timezone.utc).isoformat(),
        )
        await _save_job(redis, tenant_id, job_id, meta)
    finally:
        await hb.stop()
        await job_lock.release(tenant_id=tenant_id, kind=KIND, token=lock_token)
        for client in clients.values():
            try:
                await client.close_session()
            except Exception:
                pass
        await redis.aclose()
