"""Per-tenant mutex для длительных фоновых job'ов.

Один и тот же вид операции по тенанту не должен выполняться параллельно:
двойной запуск (kick, promote, sync) даёт дубли действий в MAX API и
гонку за прогресс job'а в Redis.

Лок — ``SET lock:{tenant}:{kind} <token> NX EX <ttl>``. Токен нужен, чтобы
job снимал только свой лок: TTL мог истечь, и ключ уже перехватил другой
запуск. Снятие — compare-and-delete через Lua, одной атомарной командой.

TTL — с запасом на самый долгий job (лимиты операций в сервисах держат
запуск в пределах ~1.5 ч); если процесс упал, лок снимется сам по TTL.
"""

from __future__ import annotations

import uuid

import structlog
from redis.asyncio import Redis

from app.config import settings

log = structlog.get_logger()

# 2 часа — с запасом на лимиты MAX_PAIRS/MAX_USERS в сервисах.
DEFAULT_TTL_SECONDS = 2 * 3600

_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class JobLockBusy(RuntimeError):
    """Задача этого вида уже выполняется для тенанта."""

    def __init__(self, tenant_id: uuid.UUID, kind: str) -> None:
        self.tenant_id = tenant_id
        self.kind = kind
        super().__init__(
            "Задача уже выполняется — дождитесь завершения предыдущего запуска"
        )


def lock_key(tenant_id: uuid.UUID, kind: str) -> str:
    return f"lock:{tenant_id}:{kind}"


def _new_redis() -> Redis:
    return Redis.from_url(settings.redis_url)


async def try_acquire(
    *,
    tenant_id: uuid.UUID,
    kind: str,
    ttl: int = DEFAULT_TTL_SECONDS,
) -> str | None:
    """Взять лок вида ``kind`` по тенанту. None — лок уже занят."""
    token = uuid.uuid4().hex
    key = lock_key(tenant_id, kind)
    redis = _new_redis()
    try:
        acquired = await redis.set(key, token, nx=True, ex=ttl)
    except Exception as exc:
        log.error(
            "job_lock.redis_unavailable",
            op="set",
            tenant_id=str(tenant_id),
            kind=kind,
            error=str(exc),
        )
        raise
    finally:
        await redis.aclose()
    if not acquired:
        log.warning("job_lock.busy", tenant_id=str(tenant_id), kind=kind)
        return None
    log.info("job_lock.acquired", tenant_id=str(tenant_id), kind=kind, ttl=ttl)
    return token


async def acquire_or_raise(
    *,
    tenant_id: uuid.UUID,
    kind: str,
    ttl: int = DEFAULT_TTL_SECONDS,
) -> str:
    """Взять лок или поднять ``JobLockBusy`` (API превращает его в 409)."""
    token = await try_acquire(tenant_id=tenant_id, kind=kind, ttl=ttl)
    if token is None:
        raise JobLockBusy(tenant_id, kind)
    return token


async def release(*, tenant_id: uuid.UUID, kind: str, token: str | None) -> bool:
    """Снять свой лок (compare-and-delete). Ошибки Redis не пробрасываем:
    лок всё равно истечёт по TTL, а падение cleanup не должно ломать job."""
    if not token:
        return False
    key = lock_key(tenant_id, kind)
    redis = _new_redis()
    try:
        removed = await redis.eval(_RELEASE_SCRIPT, 1, key, token)
    except Exception as exc:
        log.error(
            "job_lock.release_error",
            tenant_id=str(tenant_id),
            kind=kind,
            error=str(exc),
        )
        return False
    finally:
        await redis.aclose()
    if removed:
        log.info("job_lock.released", tenant_id=str(tenant_id), kind=kind)
    else:
        # Лок истёк по TTL или его перехватил другой запуск — чужой не трогаем.
        log.warning("job_lock.release_skipped", tenant_id=str(tenant_id), kind=kind)
    return bool(removed)
