"""Точка входа FastAPI.

Lifespan:
1. Startup-reaper зависших рассылок (`sending` старше N минут → `failed`).
2. Сидинг первого superadmin (если БД пустая).
3. Поднимаем один `MaxAdapter` на каждый `Bot WHERE status='active'`, токен
   расшифровываем из `bot.token_encrypted` (Fernet). Источник истины — БД.
   Управление ботами выполняется через UI `/bots`.
4. Запускаем watchdog поллеров (`services/poller_watchdog.py`): перезапускает
   мёртвые адаптеры без рестарта web.
5. Сборщик осиротевших job'ов (`services/job_heartbeat.py`): heartbeat,
   протухший после гибели процесса, переводит мету в `failed` и снимает лок.
6. Фоновые циклы: ретенция данных (`services/retention.py`), периодический
   reaper job'ов и суточная агрегация аналитики (`services/stats_agg.py`) —
   все гасятся при остановке приложения.
7. Сторож кражи токена бота (`services/bot_token_watch.py`): `get_me()` и
   `get_subscriptions()` каждого активного бота сверяются с БД; любое
   расхождение → `security.bot_token_anomaly` в лог и audit.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI
from sqlalchemy import select

from app.api import health
from app.api.v1 import router as v1_router
from app.config import settings
from app.crypto import decrypt
from app.db.models.core import Bot, BotStatus
from app.db.session import AsyncSessionLocal
from app.max_adapter import MaxAdapter


def configure_logging() -> None:
    level = logging.getLevelName(settings.log_level)
    logging.basicConfig(level=level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )


configure_logging()
log = structlog.get_logger()


async def _load_active_bots() -> list[tuple[Any, str]]:
    """Достать активные боты из БД, расшифровать токен.

    Возвращает список (Bot, plain_token). Боты с битым токеном — пропускаем
    с warning, не валим весь стартап.
    """
    out: list[tuple[Any, str]] = []
    async with AsyncSessionLocal() as s:
        bots = (
            await s.execute(
                select(Bot).where(Bot.status == BotStatus.active)
            )
        ).scalars().all()
    for b in bots:
        if not b.token_encrypted:
            log.warning("bot.token_missing", bot_id=str(b.id), name=b.name)
            continue
        try:
            token = decrypt(b.token_encrypted)
        except Exception as exc:
            log.error(
                "bot.token_decrypt_failed",
                bot_id=str(b.id), name=b.name, error=str(exc),
            )
            continue
        out.append((b, token))
    return out


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("app.start", version=app.version)

    # 1) Reaper: рестарт web посреди рассылки оставил её в `sending` навсегда —
    #    помечаем failed (requeue дал бы дубли доставки).
    try:
        from app.services.broadcast_reaper import (
            count_stale_queued,
            reap_stale_sending,
        )

        await reap_stale_sending(
            older_than_minutes=settings.broadcast_reap_stale_sending_minutes
        )
        stale_queued = await count_stale_queued()
        if stale_queued:
            log.warning(
                "broadcast.reaper.stale_queued",
                count=stale_queued,
                hint="queued старше суток — планировщик мог быть мёртв; не трогаем",
            )
    except Exception as exc:
        log.exception("broadcast.reaper.failed", error=str(exc))

    # 2) Сидинг первого superadmin (если задан в env и users пустые).
    try:
        from app.services.auth_seed import ensure_initial_superadmin
        await ensure_initial_superadmin()
    except Exception as exc:
        log.exception("auth_seed.failed", error=str(exc))

    # 3) Поднимаем адаптеры. Хранилище: bot_id (UUID или 'env-fallback') →
    #    (adapter, task). Доступно через app.state для будущей hot-reload-логики.
    running: dict[Any, tuple[MaxAdapter, asyncio.Task]] = {}
    app.state.running_adapters = running  # type: ignore[attr-defined]

    db_bots = await _load_active_bots()
    for bot_row, token in db_bots:
        try:
            adapter = MaxAdapter(
                token=token,
                bot_external_id=bot_row.bot_external_id,
            )
            task = asyncio.create_task(
                adapter.run(), name=f"max-polling-{bot_row.id}"
            )
            running[bot_row.id] = (adapter, task)
            log.info(
                "max_adapter.started",
                bot_id=str(bot_row.id),
                name=bot_row.name,
                bot_external_id=bot_row.bot_external_id,
            )
        except Exception:
            log.exception(
                "max_adapter.start_failed",
                bot_id=str(bot_row.id), name=bot_row.name,
            )
    if not running:
        log.info("max_adapter.skipped", reason="no active bots in DB")

    # 4) Watchdog поллеров: поднимает адаптеры, умершие вместе с polling-циклом.
    from app.services.poller_watchdog import build_watchdog

    watchdog = build_watchdog(app)
    watchdog_task = asyncio.create_task(watchdog.run(), name="poller-watchdog")
    app.state.watchdog_task = watchdog_task  # type: ignore[attr-defined]

    # 5) Сборщик осиротевших job'ов: процесс убили посреди job'а — мета в
    #    `running`, лок висит до TTL. Протухший heartbeat → failed + снятие лока.
    from app.services import (
        bot_token_watch,
        job_heartbeat,
        retention,
        stats_agg,
    )

    try:
        await job_heartbeat.reap_stale_jobs()
    except Exception as exc:
        log.exception("job.reaper.failed", error=str(exc))

    # 6) Фоновые циклы. Ретенция — раз в сутки; reaper — раз в минуту;
    #    аналитика — backfill при старте и пересчёт вчера раз в сутки.
    retention_task = asyncio.create_task(
        retention.run_forever(), name="retention-purge"
    )
    app.state.retention_task = retention_task  # type: ignore[attr-defined]
    job_reaper_task = asyncio.create_task(
        job_heartbeat.run_forever(), name="job-reaper"
    )
    app.state.job_reaper_task = job_reaper_task  # type: ignore[attr-defined]
    stats_task = asyncio.create_task(stats_agg.run_forever(), name="stats-agg")
    app.state.stats_task = stats_task  # type: ignore[attr-defined]

    # 7) Сторож кражи токена: раз в 15 мин сверяет get_me()/подписки с БД.
    #    При bot_token_watch_enabled=false задача сразу завершится сама.
    bot_token_watch_task = asyncio.create_task(
        bot_token_watch.run_forever(), name="bot-token-watch"
    )
    app.state.bot_token_watch_task = bot_token_watch_task  # type: ignore[attr-defined]

    try:
        yield
    finally:
        # Watchdog гасим первым — иначе он воскресит адаптеры во время shutdown.
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("watchdog.stop_failed")

        for name, task in (
            ("retention-purge", retention_task),
            ("job-reaper", job_reaper_task),
            ("stats-agg", stats_task),
            ("bot-token-watch", bot_token_watch_task),
        ):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("background.stop_failed", task=name)

        log.info("app.stop", adapters=len(running))
        # Graceful: сначала stop (закроет polling), потом cancel задачи
        for key, (adapter, task) in list(running.items()):
            try:
                await adapter.stop()
            except Exception as exc:
                log.warning("max_adapter.stop_error", key=str(key), error=str(exc))
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception) as exc:
                log.info("max_adapter.stopped", key=str(key), reason=type(exc).__name__)


app = FastAPI(
    title="ChatBot MAX platform",
    version="0.1.0",
    lifespan=lifespan,
    # Публичная схема API не нужна в проде: включается только DOCS_ENABLED=true.
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
)

app.include_router(health.router)
app.include_router(v1_router)
