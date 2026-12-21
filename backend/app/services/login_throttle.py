"""Троттлинг попыток входа: счётчики неудач в Redis и временная блокировка.

Ключ считается по паре email+IP (email хэшируется — PII в Redis не лежит).
Правила: пароль — 10 неудач подряд → блокировка 15 минут; код 2FA —
5 неудач → 15 минут. Счётчик неудач живёт окном 15 минут и сбрасывается
при успехе.

Fail-open: если Redis недоступен, проверка пропускается, а ошибка пишется
в лог (`auth.redis_unavailable`) — упавший Redis не должен блокировать
вход всем пользователям.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import structlog

log = structlog.get_logger()

LOCK_SECONDS = 15 * 60
FAIL_WINDOW_SECONDS = 15 * 60


@dataclass(frozen=True)
class ThrottlePolicy:
    scope: str
    max_fails: int
    lock_seconds: int = LOCK_SECONDS
    window_seconds: int = FAIL_WINDOW_SECONDS


PASSWORD_POLICY = ThrottlePolicy("password", max_fails=10)
TWOFA_POLICY = ThrottlePolicy("2fa", max_fails=5)


def identity_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]


def _identity(email: str, ip: str) -> str:
    return f"{identity_hash(email)}:{ip}"


def _fail_key(policy: ThrottlePolicy, identity: str) -> str:
    return f"auth:fail:{policy.scope}:{identity}"


def _lock_key(policy: ThrottlePolicy, identity: str) -> str:
    return f"auth:lock:{policy.scope}:{identity}"


async def lock_remaining(
    redis, policy: ThrottlePolicy, *, email: str, ip: str
) -> int:
    """Остаток блокировки в секундах; 0 — не заблокирован (или Redis недоступен)."""
    if redis is None:
        return 0
    try:
        ttl = await redis.ttl(_lock_key(policy, _identity(email, ip)))
    except Exception as exc:
        log.error("auth.redis_unavailable", op="ttl", scope=policy.scope, error=str(exc))
        return 0
    return ttl if ttl and ttl > 0 else 0


async def register_failure(
    redis, policy: ThrottlePolicy, *, email: str, ip: str
) -> int:
    """Инкремент счётчика неудач.

    Возвращает остаток блокировки в секундах: >0 — порог достигнут именно
    этой попыткой (ключ блокировки выставлен только что), 0 — блокировки нет.
    """
    if redis is None:
        return 0
    identity = _identity(email, ip)
    key = _fail_key(policy, identity)
    try:
        attempts = await redis.incr(key)
        if attempts == 1:
            await redis.expire(key, policy.window_seconds)
        log.warning(
            "auth.login_failed",
            email=email.strip().lower(),
            ip=ip,
            scope=policy.scope,
            attempts=int(attempts),
            max_fails=policy.max_fails,
        )
        if attempts >= policy.max_fails:
            await redis.set(
                _lock_key(policy, identity), "1", ex=policy.lock_seconds
            )
            await redis.delete(key)
            log.warning(
                "auth.login_locked",
                email=email.strip().lower(),
                ip=ip,
                scope=policy.scope,
                lock_seconds=policy.lock_seconds,
            )
            return policy.lock_seconds
        return 0
    except Exception as exc:
        log.error(
            "auth.redis_unavailable", op="incr", scope=policy.scope, error=str(exc)
        )
        return 0


async def reset_failures(
    redis, policy: ThrottlePolicy, *, email: str, ip: str
) -> None:
    if redis is None:
        return
    try:
        await redis.delete(_fail_key(policy, _identity(email, ip)))
    except Exception as exc:
        log.error(
            "auth.redis_unavailable", op="delete", scope=policy.scope, error=str(exc)
        )
