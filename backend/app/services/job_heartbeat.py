"""Heartbeat долгих фоновых job'ов и сборщик осиротевших запусков.

Job (правка рассылки, удаление участников, синк представителей УК, повышение
админов) живёт в asyncio-task внутри web-процесса. Если процесс убили (деплой,
OOM, рестарт), task пропадает вместе с ним: мета в Redis остаётся в статусе
`running`, а `job_lock` — висеть до TTL (2 часа). UI бесконечно показывает
прогресс, повторный запуск получает «уже выполняется».

Решение: пока job работает, он раз в `job_heartbeat_interval_sec` пишет
heartbeat-ключ `job:hb:{tenant}:{kind}:{job}` (TTL — `stale*4`, чтобы ключ
не исчез между тактами). Фоновый reaper раз в `job_reaper_interval_sec`
сканирует `job:hb:*`; heartbeat, не обновлявшийся дольше
`job_heartbeat_stale_sec`, означает мёртвый процесс:

1. мета переводится в `failed` (`error="process died"`), TTL 24 ч — как у
   обычных job'ов; терминальные статусы (`done`/`failed`) не перезаписываются;
2. `job_lock` снимается по сохранённому в heartbeat токену (compare-and-delete,
   чужой лок не заденет);
3. heartbeat-ключ удаляется;
4. пишется audit `job.reap` (системное действие).

На нормальном выходе `JobHeartbeat.stop()` сам удаляет ключ — reaper его
не увидит. Ошибки Redis в такте не валят job: heartbeat — диагностика,
а не критический путь.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any

import structlog
from redis.asyncio import Redis

from app.config import settings
from app.services import job_lock
from app.services.audit_service import write_audit_autocommit

log = structlog.get_logger()

HEARTBEAT_PREFIX = "job:hb:"

# TTL меты после перезаписи reaper'ом — столько же, сколько у обычного job'а.
META_TTL_SECONDS = 24 * 3600

_TERMINAL_STATUSES = {"done", "failed"}


def heartbeat_key(tenant_id: uuid.UUID, kind: str, job_id: uuid.UUID) -> str:
    return f"{HEARTBEAT_PREFIX}{tenant_id}:{kind}:{job_id}"


def _new_redis() -> Redis:
    return Redis.from_url(settings.redis_url, decode_responses=True)


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


async def beat(
    redis: Redis,
    *,
    tenant_id: uuid.UUID,
    kind: str,
    job_id: uuid.UUID,
    lock_token: str | None = None,
    meta_key: str | None = None,
) -> None:
    """Записать один heartbeat (TTL — `job_heartbeat_stale_sec * 4`)."""
    key = heartbeat_key(tenant_id, kind, job_id)
    payload = {
        "kind": kind,
        "tenant": str(tenant_id),
        "job": str(job_id),
        "lock_token": lock_token,
        "meta_key": meta_key or f"job:{tenant_id}:{kind}:{job_id}",
        "updated_at": _utcnow().isoformat(),
    }
    await redis.set(
        key,
        json.dumps(payload, ensure_ascii=False),
        ex=settings.job_heartbeat_stale_sec * 4,
    )


async def stop(
    redis: Redis,
    *,
    tenant_id: uuid.UUID,
    kind: str,
    job_id: uuid.UUID,
) -> None:
    """Удалить heartbeat-ключ на нормальном выходе job'а."""
    await redis.delete(heartbeat_key(tenant_id, kind, job_id))


class JobHeartbeat:
    """Фоновый такт heartbeat'а для одной job-функции.

    Использование:

        hb = heartbeat(tenant_id=..., kind=..., job_id=..., lock_token=...)
        await hb.start()
        try:
            ...
        finally:
            await hb.stop()

    Если `redis` не передан, клиент создаётся свой и закрывается в `stop()`;
    переданный клиент не закрывается (владелец — вызывающий код).
    """

    def __init__(
        self,
        *,
        tenant_id: uuid.UUID,
        kind: str,
        job_id: uuid.UUID,
        lock_token: str | None = None,
        meta_key: str | None = None,
        interval: float | None = None,
        redis: Redis | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.kind = kind
        self.job_id = job_id
        self.lock_token = lock_token
        self.meta_key = meta_key
        self.interval = (
            settings.job_heartbeat_interval_sec if interval is None else interval
        )
        self._redis = redis
        self._own_redis = redis is None
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def _client(self) -> Redis:
        if self._redis is None:
            self._redis = _new_redis()
        return self._redis

    async def beat_once(self) -> None:
        redis = await self._client()
        await beat(
            redis,
            tenant_id=self.tenant_id,
            kind=self.kind,
            job_id=self.job_id,
            lock_token=self.lock_token,
            meta_key=self.meta_key,
        )

    async def _loop(self) -> None:
        while True:
            try:
                await self.beat_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "job.heartbeat.failed",
                    tenant_id=str(self.tenant_id),
                    kind=self.kind,
                    job_id=str(self.job_id),
                )
            await asyncio.sleep(self.interval)

    async def start(self) -> None:
        if self._task is not None or self._stopped:
            return
        try:
            await self.beat_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "job.heartbeat.failed",
                tenant_id=str(self.tenant_id),
                kind=self.kind,
                job_id=str(self.job_id),
            )
        self._task = asyncio.create_task(
            self._loop(), name=f"job-heartbeat-{self.kind}-{self.job_id}"
        )

    async def stop(self) -> None:
        self._stopped = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        redis = self._redis
        if redis is not None:
            try:
                await stop(
                    redis,
                    tenant_id=self.tenant_id,
                    kind=self.kind,
                    job_id=self.job_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning(
                    "job.heartbeat.delete_failed",
                    tenant_id=str(self.tenant_id),
                    kind=self.kind,
                    job_id=str(self.job_id),
                )
        if self._own_redis and self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None

    async def __aenter__(self) -> "JobHeartbeat":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()


def heartbeat(
    *,
    tenant_id: uuid.UUID,
    kind: str,
    job_id: uuid.UUID,
    lock_token: str | None = None,
    meta_key: str | None = None,
    interval: float | None = None,
    redis: Redis | None = None,
) -> JobHeartbeat:
    return JobHeartbeat(
        tenant_id=tenant_id,
        kind=kind,
        job_id=job_id,
        lock_token=lock_token,
        meta_key=meta_key,
        interval=interval,
        redis=redis,
    )


async def reap_stale_jobs(
    *,
    now: datetime | None = None,
    redis: Redis | None = None,
) -> list[dict[str, str]]:
    """Пометить job'ы с протухшим heartbeat как failed и снять их лок.

    Живые heartbeat'ы (обновлялись не дольше `job_heartbeat_stale_sec`) и
    мета в терминальном статусе не трогаются.
    """
    own_redis = redis is None
    client = redis or _new_redis()
    moment = now or _utcnow()
    stale_after = settings.job_heartbeat_stale_sec
    reaped: list[dict[str, str]] = []

    try:
        async for raw_key in client.scan_iter(match=f"{HEARTBEAT_PREFIX}*", count=100):
            key = _text(raw_key)
            raw = await client.get(key)
            if raw is None:
                continue
            try:
                hb = json.loads(_text(raw))
            except (TypeError, ValueError):
                log.warning("job.reaper.bad_heartbeat", key=key)
                await client.delete(key)
                continue

            try:
                updated_at = datetime.fromisoformat(str(hb["updated_at"]))
            except (KeyError, TypeError, ValueError):
                log.warning("job.reaper.bad_heartbeat", key=key)
                await client.delete(key)
                continue
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            if (moment - updated_at).total_seconds() <= stale_after:
                continue

            try:
                tenant_id = uuid.UUID(str(hb["tenant"]))
                job_id = uuid.UUID(str(hb["job"]))
            except (KeyError, TypeError, ValueError):
                log.warning("job.reaper.bad_heartbeat", key=key)
                await client.delete(key)
                continue
            kind = str(hb.get("kind") or "")
            meta_key = str(hb.get("meta_key") or f"job:{tenant_id}:{kind}:{job_id}")

            meta_missing = False
            meta_updated = False
            raw_meta = await client.get(meta_key)
            if raw_meta is None:
                meta_missing = True
            else:
                try:
                    meta = json.loads(_text(raw_meta))
                except (TypeError, ValueError):
                    meta = None
                if isinstance(meta, dict):
                    if meta.get("status") not in _TERMINAL_STATUSES:
                        meta.update(
                            status="failed",
                            error="process died",
                            finished_at=moment.isoformat(),
                        )
                        await client.set(
                            meta_key,
                            json.dumps(meta, ensure_ascii=False),
                            ex=META_TTL_SECONDS,
                        )
                        meta_updated = True
                else:
                    log.warning("job.reaper.bad_meta", key=meta_key)
                    meta_missing = True

            if meta_updated:
                await write_audit_autocommit(
                    tenant_id=tenant_id,
                    actor_user_id=None,
                    action="job.reap",
                    target_type=kind or None,
                    target_id=str(job_id),
                    payload={
                        "error": "process died",
                        "meta_key": meta_key,
                        "heartbeat_updated_at": updated_at.isoformat(),
                    },
                )

            lock_token = hb.get("lock_token")
            if lock_token:
                try:
                    await job_lock.release(
                        tenant_id=tenant_id,
                        kind=kind,
                        token=str(lock_token),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "job.reaper.lock_release_failed",
                        tenant_id=str(tenant_id),
                        kind=kind,
                        job_id=str(job_id),
                    )

            await client.delete(key)
            if meta_updated:
                reaped.append({"tenant": str(tenant_id), "kind": kind, "job": str(job_id)})
            else:
                log.info(
                    "job.reaper.orphan_heartbeat",
                    tenant_id=str(tenant_id),
                    kind=kind,
                    job_id=str(job_id),
                    meta_missing=meta_missing,
                )
    finally:
        if own_redis:
            await client.aclose()

    if reaped:
        log.info("job.reaper.reaped", count=len(reaped))
    return reaped


async def run_forever() -> None:
    """Фоновый цикл сборщика осиротевших job'ов."""
    while True:
        try:
            await reap_stale_jobs()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("job.reaper.failed")
        await asyncio.sleep(settings.job_reaper_interval_sec)
