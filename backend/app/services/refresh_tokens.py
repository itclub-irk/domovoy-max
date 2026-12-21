"""Ротация и отзыв refresh-токенов.

Схема — denylist одиночных токенов + счётчик-эпоха пользователя:

- у каждого refresh есть `jti`; при ротации старый jti кладётся в Redis
  (`auth:refresh:revoked:<jti>`) с TTL равным остатку жизни самого токена
  (exp − now), поэтому ключи не копятся. Повторное использование уже
  погашенного jti трактуется как кража (reuse detection) → 401 и отзыв
  всех сессий пользователя;
- у пользователя есть счётчик `auth:refresh:epoch:<user_id>`, значение
  которого вшито в refresh как `ver`. Массовый отзыв (смена пароля, reset,
  отключение 2FA, деактивация, reuse detection) делает INCR — все ранее
  выданные refresh становятся невалидными мгновенно, без перебора ключей
  по jti и без сравнения по времени (секундная точность `iat` не годится:
  токен, выданный в ту же секунду, что и отзыв, иначе выжил бы);
- у счётчика нет TTL намеренно: истёкший счётчик «воскресил» бы токены,
  выданные до отзыва;
- токены без `jti`/`ver` (выданы до деплоя) продолжают работать до своего
  exp: их отзыв при ротации идёт по ключу от хэша самого токена (сам токен
  в Redis не пишем), а `ver` считается нулевым — т.е. первый же массовый
  отзыв после деплоя такие токены гасит, но сам деплой их не разлогинивает.

Fail-open (как в login_throttle): если Redis недоступен, проверки
пропускаются с логом `auth.redis_unavailable` — падение Redis не должно
массово разлогинивать пользователей. Цена: токены, отозванные в момент
аварии, доживают до своего exp.
"""

from __future__ import annotations

import enum
import hashlib
import uuid
from datetime import datetime, timezone

import structlog

log = structlog.get_logger()

# Значения ключа denylist: чем токен погашен. Отдельно от «погашен ротацией»,
# чтобы logout в одной вкладке не считался кражей при refresh из другой.
REVOKED_ROTATED = "rotated"
REVOKED_LOGOUT = "logout"


class ClaimResult(str, enum.Enum):
    first = "first"          # токен только что погашен — можно ротировать
    reused = "reused"        # уже погашен ротацией → reuse detection
    logged_out = "logged_out"  # погашен logout → просто 401, без отзыва цепочки
    unknown = "unknown"      # Redis недоступен → fail-open


def _revoked_key(token: str, payload: dict) -> str:
    jti = payload.get("jti")
    if jti:
        return f"auth:refresh:revoked:{jti}"
    # Токен, выданный до деплоя ротации: jti нет, но отозвать его всё равно
    # нужно — ключ считаем от хэша самого токена.
    digest = hashlib.sha256(token.encode()).hexdigest()[:32]
    return f"auth:refresh:revoked:legacy-{digest}"


def _epoch_key(user_id: uuid.UUID | str) -> str:
    return f"auth:refresh:epoch:{user_id}"


def _remaining_ttl(payload: dict) -> int:
    """Сколько секунд токен ещё жив — столько же держим запись об отзыве."""
    exp = int(payload.get("exp") or 0)
    return max(0, exp - int(datetime.now(tz=timezone.utc).timestamp()))


def epoch_outdated(payload: dict, epoch: int | None) -> bool:
    """Токен выдан под старой (или неизвестной) эпохой пользователя.

    `epoch is None` — Redis недоступен, проверку пропускаем (fail-open).
    Токены без `ver` (легаси) считаются нулевой эпохой.
    """
    if epoch is None:
        return False
    return int(payload.get("ver") or 0) != epoch


async def current_epoch(redis, user_id: uuid.UUID | str) -> int | None:
    """Текущая эпоха пользователя; None — Redis недоступен (fail-open)."""
    if redis is None:
        return None
    try:
        value = await redis.get(_epoch_key(user_id))
    except Exception as exc:
        log.error(
            "auth.redis_unavailable", op="get", scope="refresh_epoch", error=str(exc)
        )
        return None
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


async def revoke_all_for_user(redis, user_id: uuid.UUID | str) -> None:
    """Отозвать все refresh пользователя: INCR эпохи."""
    if redis is None:
        return
    try:
        await redis.incr(_epoch_key(user_id))
    except Exception as exc:
        log.error(
            "auth.redis_unavailable", op="incr", scope="refresh_epoch", error=str(exc)
        )


async def revoke(
    redis,
    *,
    token: str,
    payload: dict,
    reason: str = REVOKED_LOGOUT,
) -> None:
    """Погасить один refresh (logout). Идемпотентно, без reuse-логики."""
    if redis is None:
        return
    ttl = _remaining_ttl(payload)
    if ttl <= 0:
        return
    try:
        await redis.set(_revoked_key(token, payload), reason, ex=ttl)
    except Exception as exc:
        log.error(
            "auth.redis_unavailable", op="set", scope="refresh_revoke", error=str(exc)
        )


async def claim(redis, *, token: str, payload: dict) -> ClaimResult:
    """Атомарно погасить refresh перед ротацией.

    SET NX — единственная операция, поэтому два параллельных /refresh с одним
    токеном не оба проходят: второй получает `reused`.
    """
    if redis is None:
        return ClaimResult.unknown
    ttl = _remaining_ttl(payload)
    if ttl <= 0:
        return ClaimResult.unknown
    key = _revoked_key(token, payload)
    try:
        stored = await redis.set(key, REVOKED_ROTATED, ex=ttl, nx=True)
        if stored:
            return ClaimResult.first
        reason = await redis.get(key)
    except Exception as exc:
        log.error(
            "auth.redis_unavailable", op="set", scope="refresh_revoke", error=str(exc)
        )
        return ClaimResult.unknown
    if reason == REVOKED_ROTATED:
        return ClaimResult.reused
    return ClaimResult.logged_out
