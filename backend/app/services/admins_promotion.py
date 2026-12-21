"""Массовое назначение/снятие админ-прав в чатах по сегменту.

Оператор назначает пользователю(-ям) права администратора сразу во многих
чатах — по всему тенанту, гео-сегменту,
группе или явному списку чатов. Типовые сценарии: выдать права новому
сотруднику Службы на все чаты района; снять права уволенному.

Отличие от синхронизации представителей УК (uk_representatives.py): та —
реестр и автоподдержание «своих» людей в чатах УК, эта — разовая ручная
операция по произвольному сегменту и произвольному набору прав.

Задача длительная — фоновый asyncio-task, прогресс в Redis (24 ч),
паттерн members_removal.py.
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
from app.services.members_removal import resolve_target_chats

log = structlog.get_logger()

KIND = "admins_promotion"
JOB_TTL_SECONDS = 24 * 3600
MAX_PAIRS = 2000
MAX_STORED_ERRORS = 50
MAX_USERS = 50

# Доступные права (ChatPermission) с подписями для UI: представитель УК
# получает полное ведение чата, модератор — без управления админами и инфо чата.
AVAILABLE_PERMISSIONS: dict[str, str] = {
    "read_all_messages": "Читать все сообщения",
    "write": "Писать сообщения",
    "add_remove_members": "Добавлять/удалять участников",
    "add_admins": "Назначать администраторов",
    "pin_message": "Закреплять сообщения",
    "change_chat_info": "Изменять информацию о чате",
}

# Готовые группы прав (пресеты для UI).
PERMISSION_PRESETS: dict[str, dict[str, Any]] = {
    "uk_admin": {
        "label": "Представитель УК (полные)",
        "permissions": list(AVAILABLE_PERMISSIONS),
    },
    "moderator": {
        "label": "Модератор",
        "permissions": [
            "read_all_messages",
            "write",
            "add_remove_members",
            "pin_message",
        ],
    },
}

_TASKS: set[asyncio.Task] = set()


def _job_key(tenant_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return f"region:adminjob:{tenant_id}:{job_id}"


async def _new_redis() -> Redis:
    return Redis.from_url(settings.redis_url)


async def _save_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID, meta: dict) -> None:
    await redis.set(_job_key(tenant_id, job_id), json.dumps(meta, ensure_ascii=False), ex=JOB_TTL_SECONDS)


async def _load_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    raw = await redis.get(_job_key(tenant_id, job_id))
    return json.loads(raw) if raw is not None else None


def validate_permissions(permissions: list[str]) -> list[str]:
    """Проверить ключи прав по AVAILABLE_PERMISSIONS; вернуть как есть."""
    unknown = [p for p in permissions if p not in AVAILABLE_PERMISSIONS]
    if unknown:
        raise ValueError(
            f"Неизвестные права: {', '.join(unknown)}. "
            f"Доступные: {', '.join(AVAILABLE_PERMISSIONS)}"
        )
    if not permissions:
        raise ValueError("Нужен хотя бы один пункт прав")
    return permissions


async def start_promotion(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    user_ids: list[int],
    permissions: list[str],
    target: dict,
    revoke: bool = False,
) -> dict:
    """Валидация, создание job'а в Redis и запуск фоновой задачи.

    revoke=True — снять права админа (RemoveAdmin), permissions игнорируются.
    Параллельный запуск promotion/revoke по тенанту запрещён общим локом
    (``job_lock.JobLockBusy`` → API 409); снимается в ``_run_promotion``.
    """
    if not revoke:
        validate_permissions(permissions)
    if not user_ids:
        raise ValueError("Пустой список пользователей")
    if len(user_ids) > MAX_USERS:
        raise ValueError(f"Слишком много пользователей (лимит {MAX_USERS})")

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
            "action": "revoke" if revoke else "promote",
            "user_ids": user_ids,
            "permissions": [] if revoke else permissions,
            "chats_total": len(chats),
            "total_pairs": pairs,
            "processed": 0,
            "done": 0,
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
            _run_promotion(
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                job_id=job_id,
                user_ids=user_ids,
                permissions=[] if revoke else permissions,
                chats=chats,
                revoke=revoke,
                lock_token=lock_token,
            )
        )
    except BaseException:
        await job_lock.release(tenant_id=tenant_id, kind=KIND, token=lock_token)
        raise

    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)

    return {"job_id": job_id, "total_pairs": pairs, "chats_total": len(chats)}


async def get_promotion_job(*, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    redis = await _new_redis()
    try:
        return await _load_job(redis, tenant_id, job_id)
    finally:
        await redis.aclose()


async def _run_promotion(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    job_id: uuid.UUID,
    user_ids: list[int],
    permissions: list[str],
    chats: list[Chat],
    revoke: bool,
    lock_token: str,
) -> None:
    from maxapi.enums.chat_permission import ChatPermission
    from maxapi.methods.add_admin_chat import AddAdminChat
    from maxapi.methods.remove_admin import RemoveAdmin
    from maxapi.types.users import ChatAdmin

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

    perms = [ChatPermission(p) for p in permissions]
    processed = done = failed = 0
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
                processed += len(user_ids)
                failed += len(user_ids)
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
                    if revoke:
                        await RemoveAdmin(
                            bot=client, chat_id=chat.external_chat_id, user_id=uid
                        ).fetch()
                    else:
                        await AddAdminChat(
                            bot=client,
                            chat_id=chat.external_chat_id,
                            admins=[ChatAdmin(user_id=uid, permissions=perms)],
                        ).fetch()
                    done += 1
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
                    meta.update(processed=processed, done=done, failed=failed, errors=errors)
                    await _save_job(redis, tenant_id, job_id, meta)

        meta.update(
            status="done", processed=processed, done=done, failed=failed, errors=errors,
            finished_at=datetime.now(tz=timezone.utc).isoformat(),
        )
        await _save_job(redis, tenant_id, job_id, meta)

        await write_audit_autocommit(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action="admins.revoke" if revoke else "admins.promote",
            target_type="external_user",
            target_id=None,
            payload={
                "user_ids": user_ids,
                "permissions": permissions,
                "chats_total": len(chats),
                "done": done,
                "failed": failed,
                "job_id": str(job_id),
            },
        )
        log.info("admins.promotion.done", tenant_id=str(tenant_id), job_id=str(job_id),
                 revoke=revoke, done=done, failed=failed)
    except Exception as exc:
        log.exception("admins.promotion.failed", tenant_id=str(tenant_id), job_id=str(job_id))
        meta.update(
            status="failed", processed=processed, done=done, failed=failed,
            errors=errors, error=str(exc),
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
