"""Синхронизация представителей УК с чатами их УК.

Для каждого активного представителя бот добавляет его во все активные чаты
его УК (`Chat.geo_uk_name == uk_name`) и назначает админом с набором прав
представителя УК. Убывших (is_active=False) — удаляет из чатов (опция
remove_deactivated). Каждый чат обслуживается токеном своего бота.

Задача длительная (УК × чаты) — фоновый asyncio-task, прогресс в Redis
(job живёт 24 ч), паттерн повторяет members_removal.py.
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
from app.db.models.region import UkRepresentative
from app.db.session import AsyncSessionLocal
from app.services import job_lock
from app.services.audit_service import write_audit_autocommit
from app.services.job_heartbeat import heartbeat
from app.services.max_factory import make_max_bot

log = structlog.get_logger()

KIND = "uk_representatives_sync"
JOB_TTL_SECONDS = 24 * 3600
# Защита от запуска «на сутки»: пары представитель×чат сверх лимита требуют
# синхронизировать по одной УК.
MAX_PAIRS = 2000
MAX_STORED_ERRORS = 50

# Набор прав представителя УК для полного ведения чата дома.
REPRESENTATIVE_PERMISSIONS = [
    "read_all_messages",
    "add_remove_members",
    "add_admins",
    "pin_message",
    "write",
    "change_chat_info",
]

_TASKS: set[asyncio.Task] = set()


def _job_key(tenant_id: uuid.UUID, job_id: uuid.UUID) -> str:
    return f"region:uksync:{tenant_id}:{job_id}"


async def _new_redis() -> Redis:
    return Redis.from_url(settings.redis_url)


async def _save_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID, meta: dict) -> None:
    await redis.set(_job_key(tenant_id, job_id), json.dumps(meta, ensure_ascii=False), ex=JOB_TTL_SECONDS)


async def _load_job(redis: Redis, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    raw = await redis.get(_job_key(tenant_id, job_id))
    return json.loads(raw) if raw is not None else None


def _chat_admin(user_id: int, permissions: list[str]):
    """ChatAdmin для AddAdminChat по строковым именам прав."""
    from maxapi.enums.chat_permission import ChatPermission
    from maxapi.types.users import ChatAdmin

    perms = [ChatPermission(p) for p in permissions]
    return ChatAdmin(user_id=user_id, permissions=perms)


async def _retry(operation, *args, max_retries: int = 3, delay: float = 1.0, **kwargs):
    """Повторные попытки с экспоненциальной задержкой (до 3 попыток).

    Возвращает (успех, результат-или-исключение).
    """
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            return True, await operation(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 — классифицируем текст ниже
            last_error = exc
            if attempt < max_retries - 1:
                await asyncio.sleep(delay * (2 ** attempt))
    return False, last_error


def _classify_error(exc: Exception | None) -> str:
    """Человекочитаемая категория ошибки синхронизации."""
    s = str(exc).lower() if exc else ""
    if "not found" in s:
        return "Пользователь не найден в MAX"
    if "blocked" in s:
        return "Пользователь заблокировал бота или запретил добавление"
    if "privacy" in s:
        return "Настройки приватности пользователя"
    return f"Ошибка MAX API: {str(exc)[:150]}" if exc else "Неизвестная ошибка"


async def start_sync(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    uk_names: list[str] | None = None,
    remove_deactivated: bool = True,
) -> dict:
    """Валидация, создание job'а в Redis и запуск фоновой синхронизации.

    uk_names=None — синхронизировать всех представителей тенанта.
    Параллельный запуск по тенанту запрещён локом в Redis
    (``job_lock.JobLockBusy`` → API 409); снимается в ``_run_sync``.
    """
    lock_token = await job_lock.acquire_or_raise(tenant_id=tenant_id, kind=KIND)
    try:
        async with AsyncSessionLocal() as s:
            q = select(UkRepresentative).where(UkRepresentative.tenant_id == tenant_id)
            if uk_names:
                q = q.where(UkRepresentative.uk_name.in_(uk_names))
            reps = list((await s.execute(q)).scalars().all())
            active_reps = [r for r in reps if r.is_active]
            uk_set = {r.uk_name for r in reps}
            chats_count = 0
            if uk_set:
                chats_count = len((await s.execute(select(Chat).where(
                    Chat.tenant_id == tenant_id,
                    Chat.is_active.is_(True),
                    Chat.status == "active",
                    Chat.chat_type != "dialog",
                    Chat.geo_uk_name.in_(uk_set),
                ))).scalars().all())

        if not reps:
            raise ValueError(
                "Нет представителей для синхронизации"
                + (f" по УК: {', '.join(uk_names)}" if uk_names else "")
            )
        pairs = len(active_reps) * chats_count
        if pairs > MAX_PAIRS:
            raise ValueError(
                f"Слишком много операций: ~{pairs} представитель×чат (лимит {MAX_PAIRS}). "
                "Синхронизируйте по одной УК."
            )

        job_id = uuid.uuid4()
        meta = {
            "status": "running",
            "uk_names": sorted(uk_set),
            "remove_deactivated": remove_deactivated,
            "reps_total": len(reps),
            "chats_total": chats_count,
            "processed": 0,
            "added": 0,
            "promoted": 0,
            "already": 0,
            "removed": 0,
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
            _run_sync(
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                job_id=job_id,
                remove_deactivated=remove_deactivated,
                uk_names=uk_names,
                lock_token=lock_token,
            )
        )
    except BaseException:
        await job_lock.release(tenant_id=tenant_id, kind=KIND, token=lock_token)
        raise

    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)

    return {"job_id": job_id, "reps_total": len(reps), "chats_total": chats_count}


async def get_sync_job(*, tenant_id: uuid.UUID, job_id: uuid.UUID) -> dict | None:
    redis = await _new_redis()
    try:
        return await _load_job(redis, tenant_id, job_id)
    finally:
        await redis.aclose()


async def _run_sync(
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    job_id: uuid.UUID,
    remove_deactivated: bool,
    uk_names: list[str] | None,
    lock_token: str,
) -> None:
    from maxapi.methods.add_admin_chat import AddAdminChat
    from maxapi.methods.add_members_chat import AddMembersChat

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

    processed = added = promoted = already = removed = failed = 0
    errors: list[dict] = []

    def _err(chat_ext: int, user_id: int, msg: str) -> None:
        if len(errors) < MAX_STORED_ERRORS:
            errors.append({"chat": chat_ext, "user": user_id, "error": msg})

    try:
        async with AsyncSessionLocal() as s:
            q = select(UkRepresentative).where(UkRepresentative.tenant_id == tenant_id)
            if uk_names:
                q = q.where(UkRepresentative.uk_name.in_(uk_names))
            reps = list((await s.execute(q)).scalars().all())
            chats = list((await s.execute(select(Chat).where(
                Chat.tenant_id == tenant_id,
                Chat.is_active.is_(True),
                Chat.status == "active",
                Chat.chat_type != "dialog",
                Chat.geo_uk_name.in_({r.uk_name for r in reps}) if reps else Chat.id.is_(None),
            ))).scalars().all())
            bots = (await s.execute(select(Bot).where(
                Bot.tenant_id == tenant_id, Bot.status == BotStatus.active
            ))).scalars().all()
        tokens = {b.id: decrypt(b.token_encrypted) for b in bots if b.token_encrypted}

        chats_by_uk: dict[str, list[Chat]] = {}
        for c in chats:
            if c.geo_uk_name:
                chats_by_uk.setdefault(c.geo_uk_name, []).append(c)

        for rep in reps:
            rep_chats = chats_by_uk.get(rep.uk_name, [])
            for chat in rep_chats:
                await asyncio.sleep(interval)
                token = tokens.get(chat.bot_id)
                if token is None:
                    processed += 1
                    failed += 1
                    _err(chat.external_chat_id, rep.external_user_id, "нет активного токена бота")
                    continue
                client = clients.get(chat.bot_id)
                if client is None:
                    client = make_max_bot(token)
                    clients[chat.bot_id] = client

                if not rep.is_active:
                    # Убывший представитель — вычищаем из чата (без бана).
                    if remove_deactivated:
                        ok, exc = await _retry(
                            client.kick_chat_member,
                            chat.external_chat_id, rep.external_user_id, False,
                        )
                        if ok:
                            removed += 1
                        else:
                            failed += 1
                            _err(chat.external_chat_id, rep.external_user_id, _classify_error(exc))
                    processed += 1
                    continue

                # Активный: проверить членство → добавить → назначить админом.
                is_member = is_admin = False
                try:
                    member = await client.get_chat_member(
                        chat_id=chat.external_chat_id, user_id=rep.external_user_id
                    )
                    if member is not None:
                        is_member = True
                        is_admin = bool(getattr(member, "is_admin", False))
                except Exception:
                    is_member = False  # «не найден» — будем добавлять

                if not is_member:
                    ok, exc = await _retry(
                        AddMembersChat(
                            bot=client, chat_id=chat.external_chat_id,
                            user_ids=[rep.external_user_id],
                        ).fetch
                    )
                    await asyncio.sleep(interval)
                    if ok:
                        added += 1
                    else:
                        failed += 1
                        _err(chat.external_chat_id, rep.external_user_id, _classify_error(exc))
                        processed += 1
                        continue
                elif not (rep.make_admin and not is_admin):
                    already += 1

                if rep.make_admin and not is_admin:
                    ok, exc = await _retry(
                        AddAdminChat(
                            bot=client, chat_id=chat.external_chat_id,
                            admins=[_chat_admin(rep.external_user_id, REPRESENTATIVE_PERMISSIONS)],
                        ).fetch
                    )
                    if ok:
                        promoted += 1
                    else:
                        failed += 1
                        _err(chat.external_chat_id, rep.external_user_id,
                             "добавлен, но не назначен админом: " + _classify_error(exc))

                processed += 1
                if processed % 5 == 0:
                    meta.update(processed=processed, added=added, promoted=promoted,
                                already=already, removed=removed, failed=failed, errors=errors)
                    await _save_job(redis, tenant_id, job_id, meta)

        meta.update(
            status="done", processed=processed, added=added, promoted=promoted,
            already=already, removed=removed, failed=failed, errors=errors,
            finished_at=datetime.now(tz=timezone.utc).isoformat(),
        )
        await _save_job(redis, tenant_id, job_id, meta)

        await write_audit_autocommit(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action="ukrep.sync",
            target_type="tenant",
            target_id=str(tenant_id),
            payload={
                "uk_names": meta.get("uk_names"),
                "remove_deactivated": remove_deactivated,
                "added": added, "promoted": promoted, "already": already,
                "removed": removed, "failed": failed,
                "job_id": str(job_id),
            },
        )
        log.info("ukrep.sync.done", tenant_id=str(tenant_id), job_id=str(job_id),
                 added=added, promoted=promoted, removed=removed, failed=failed)
    except Exception as exc:
        log.exception("ukrep.sync.failed", tenant_id=str(tenant_id), job_id=str(job_id))
        meta.update(
            status="failed", processed=processed, added=added, promoted=promoted,
            already=already, removed=removed, failed=failed, errors=errors,
            error=str(exc), finished_at=datetime.now(tz=timezone.utc).isoformat(),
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
