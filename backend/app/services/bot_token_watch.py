"""Сторожевой job аномалий токена и подписок бота.

Платформа работает long-polling'ом, поэтому у бота НЕ должно быть
webhook-подписок, а `get_me()` обязан совпадать с записью в БД
(`bot_external_id`, `username`). Появление подписки или подмена identity
означает, что токен утёк и используется кем-то ещё (или бот пересоздан
вне платформы).

Раз в `bot_token_watch_interval_sec` (дефолт 900 с) для каждого активного
бота:
1. расшифровываем токен, `get_me()` → сверка `user_id` / `username` с БД;
2. `get_subscriptions()` → любая подписка = аномалия;
3. при аномалии — `log.error("security.bot_token_anomaly", ...)` и
   audit-запись `security.bot_token_anomaly` (tenant бота, target — бот).

Антиспам: не чаще раза в `bot_token_watch_alert_cooldown_sec` (дефолт 3600 с)
на бота — ключ Redis `security:bot_token_anomaly:{bot_id}` через `SET NX EX`.
Если Redis недоступен, дедупликация пропускается (лучше лишний алерт, чем
пропущенная кража токена).

Ошибки MAX API (сеть, 5xx, 401) намеренно не алертят: временный сбой не
должен выглядеть как инцидент ИБ. Они пишутся в debug.

Запуск — фоновая задача в `app/main.py` (`run_forever`).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import structlog
from redis.asyncio import Redis
from sqlalchemy import select

from app.config import settings
from app.crypto import decrypt
from app.db.models.core import Bot, BotStatus
from app.db.session import AsyncSessionLocal
from app.services.audit_service import write_audit_autocommit
from app.services.max_factory import make_max_bot

log = structlog.get_logger()

ALERT_ACTION = "security.bot_token_anomaly"
_COOLDOWN_KEY = "security:bot_token_anomaly:{bot_id}"


@dataclass
class BotCheck:
    """Результат опроса одного бота."""

    bot_id: Any
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    actual_external_id: int | None = None
    actual_username: str | None = None
    subscriptions: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.anomalies

    @property
    def reasons(self) -> list[str]:
        return sorted({str(a.get("kind")) for a in self.anomalies})


def _norm_username(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lstrip("@").lower()
    return text or None


def _identity_anomalies(bot_row: Any, me: Any) -> list[dict[str, Any]]:
    anomalies: list[dict[str, Any]] = []

    expected_id = getattr(bot_row, "bot_external_id", None)
    actual_id = getattr(me, "user_id", None)
    if actual_id is not None:
        try:
            actual_id = int(actual_id)
        except (TypeError, ValueError):
            actual_id = None
    if (
        expected_id is not None
        and actual_id is not None
        and int(expected_id) != actual_id
    ):
        anomalies.append(
            {
                "kind": "identity_mismatch",
                "expected": int(expected_id),
                "actual": actual_id,
            }
        )

    expected_username = _norm_username(getattr(bot_row, "username", None))
    actual_username = _norm_username(getattr(me, "username", None))
    if (
        expected_username is not None
        and actual_username is not None
        and expected_username != actual_username
    ):
        anomalies.append(
            {
                "kind": "username_mismatch",
                "expected": expected_username,
                "actual": actual_username,
            }
        )

    return anomalies


def _subscription_urls(response: Any) -> list[str]:
    if response is None:
        return []
    raw = getattr(response, "subscriptions", None)
    if raw is None and isinstance(response, (list, tuple, set)):
        raw = response
    urls: list[str] = []
    for item in raw or []:
        url = getattr(item, "url", None)
        if url is None and isinstance(item, dict):
            url = item.get("url")
        if url:
            urls.append(str(url))
    return urls


async def _close_client(client: Any) -> None:
    close = getattr(client, "close_session", None)
    if not callable(close):
        return
    try:
        await close()
    except Exception as exc:
        log.debug("security.bot_token_watch.close_failed", error=str(exc))


async def check_bot(
    bot_row: Any,
    token: str,
    *,
    bot_factory: Callable[[str], Any] | None = None,
) -> BotCheck:
    """Опросить одного бота. Ошибки API пробрасываются вызывающему."""
    make_bot = bot_factory or make_max_bot
    result = BotCheck(bot_id=getattr(bot_row, "id", None))
    client = make_bot(token)
    try:
        me = await client.get_me()
        actual_id = getattr(me, "user_id", None)
        try:
            result.actual_external_id = int(actual_id) if actual_id is not None else None
        except (TypeError, ValueError):
            result.actual_external_id = None
        result.actual_username = getattr(me, "username", None)
        result.anomalies.extend(_identity_anomalies(bot_row, me))

        getter = getattr(client, "get_subscriptions", None)
        if getter is None:
            log.warning(
                "security.bot_token_watch.no_get_subscriptions",
                bot_id=str(result.bot_id),
            )
        else:
            subscriptions = await getter()
            result.subscriptions = _subscription_urls(subscriptions)
            for url in result.subscriptions:
                result.anomalies.append({"kind": "webhook_subscription", "url": url})
    finally:
        await _close_client(client)
    return result


async def _should_alert(redis: Any, bot_id: Any) -> bool:
    """True — окно антиспама свободно (или Redis недоступен)."""
    if redis is None:
        return True
    key = _COOLDOWN_KEY.format(bot_id=bot_id)
    try:
        acquired = await redis.set(
            key,
            "1",
            nx=True,
            ex=settings.bot_token_watch_alert_cooldown_sec,
        )
    except Exception as exc:
        log.warning(
            "security.bot_token_watch.redis_failed",
            bot_id=str(bot_id),
            error=str(exc),
        )
        return True
    return bool(acquired)


def _alert_payload(bot_row: Any, check: BotCheck) -> dict[str, Any]:
    return {
        "bot_id": str(getattr(bot_row, "id", "")),
        "bot_name": getattr(bot_row, "name", None),
        "reasons": check.reasons,
        "anomalies": check.anomalies,
        "expected_external_id": getattr(bot_row, "bot_external_id", None),
        "actual_external_id": check.actual_external_id,
        "expected_username": getattr(bot_row, "username", None),
        "actual_username": check.actual_username,
        "subscriptions": check.subscriptions,
    }


async def run_once(
    *,
    session_factory: Callable[[], Any] | None = None,
    bot_factory: Callable[[str], Any] | None = None,
    decrypt_fn: Callable[[str], str] | None = None,
    audit_writer: Callable[..., Awaitable[Any]] | None = None,
    redis_client: Any | None = None,
) -> dict[str, int]:
    """Один проход по активным ботам. Возвращает счётчики."""
    factory = session_factory or AsyncSessionLocal
    decrypt_token = decrypt_fn or decrypt
    write_audit = audit_writer or write_audit_autocommit

    counters = {"checked": 0, "anomalies": 0, "alerts": 0}

    async with factory() as session:
        bots = (
            await session.execute(select(Bot).where(Bot.status == BotStatus.active))
        ).scalars().all()

    owned_redis = False
    if redis_client is None:
        redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
        owned_redis = True

    try:
        for bot_row in bots:
            bot_id = getattr(bot_row, "id", None)
            token_encrypted = getattr(bot_row, "token_encrypted", None)
            if not token_encrypted:
                log.warning("security.bot_token_watch.token_missing", bot_id=str(bot_id))
                continue
            try:
                token = decrypt_token(token_encrypted)
            except Exception as exc:
                log.warning(
                    "security.bot_token_watch.token_decrypt_failed",
                    bot_id=str(bot_id),
                    error=str(exc),
                )
                continue

            counters["checked"] += 1
            try:
                check = await check_bot(bot_row, token, bot_factory=bot_factory)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Сеть/5xx/401 — не инцидент ИБ, не алертим.
                log.debug(
                    "security.bot_token_watch.api_error",
                    bot_id=str(bot_id),
                    error=str(exc),
                )
                continue

            if check.ok:
                continue

            counters["anomalies"] += 1
            if not await _should_alert(redis_client, bot_id):
                log.debug(
                    "security.bot_token_watch.suppressed",
                    bot_id=str(bot_id),
                    reasons=check.reasons,
                )
                continue

            payload = _alert_payload(bot_row, check)
            log.error(
                "security.bot_token_anomaly",
                tenant_id=str(getattr(bot_row, "tenant_id", "")),
                **payload,
            )
            try:
                await write_audit(
                    tenant_id=getattr(bot_row, "tenant_id", None),
                    actor_user_id=None,
                    action=ALERT_ACTION,
                    target_type="bot",
                    target_id=str(bot_id),
                    payload=payload,
                )
                counters["alerts"] += 1
            except Exception as exc:
                log.warning(
                    "security.bot_token_watch.audit_failed",
                    bot_id=str(bot_id),
                    error=str(exc),
                )
    finally:
        if owned_redis:
            try:
                await redis_client.aclose()
            except Exception:
                pass

    log.info("security.bot_token_watch.done", **counters)
    return counters


async def run_forever() -> None:
    """Фоновый цикл сторожа (отменяется при остановке приложения)."""
    if not settings.bot_token_watch_enabled:
        log.info("security.bot_token_watch.disabled")
        return
    interval = max(30, settings.bot_token_watch_interval_sec)
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("security.bot_token_watch.failed")
        await asyncio.sleep(interval)
