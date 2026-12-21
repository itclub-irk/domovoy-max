"""Watchdog поллеров ботов: находит мёртвые адаптеры и поднимает их.

`MaxAdapter.run()` завершается вместе с polling-циклом (ошибка `get_me`,
сетевой сбой, падение Dispatcher'а). Внутри адаптера живёт
`BroadcastScheduler`, поэтому мёртвый поллер — это ещё и бот, который молчит,
и рассылки которого висят в `queued`. До watchdog'а лечилось только
рестартом web-приложения (на проде так «умирали» 5 ботов).

Раз в `poller_watchdog_interval_sec` обходим `app.state.running_adapters`:
- задача завершилась (`task.done()`) с исключением или без — рестарт;
- бот `active` в БД, но записи в реестре нет — рестарт;
- задача жива — не трогаем; после `poller_restart_stable_sec` стабильной
  работы сбрасываем накопленный backoff.

Backoff экспоненциальный: `initial * 2^(n-1)`, потолок `max`. После
`poller_restart_dead_after` рестартов подряд без стабильной работы пишем
`watchdog.bot_dead` уровня error. Отдельного alert-gw в проекте нет
(проверено grep'ом notify/alert: только SMTP-письма tenant_admin'ам и
bot_messenger от имени самого бота — для мёртвого бота оба канала не годятся),
поэтому эскалация — лог-событие для внешнего мониторинга.

Мутации реестра идут под `adapter_runtime.control_lock` и проверяют, что
перезапускаем именно ту задачу, которую увидели мёртвой (`expected_task`),
иначе ручной start/stop через API мог бы породить дубль поллера.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import structlog
from sqlalchemy import select

from app.config import settings
from app.crypto import decrypt
from app.db.models.core import Bot, BotStatus
from app.db.session import AsyncSessionLocal
from app.services.adapter_runtime import control_lock

log = structlog.get_logger()

STARTED = "started"
FAILED = "failed"
SKIPPED = "skipped"

# Сколько ждём graceful-stop старого адаптера, чтобы не заблокировать лок
# навсегда, если redis/dispatcher зависли.
_OLD_STOP_TIMEOUT_SEC = 10.0


@dataclass
class _RestartState:
    attempts: int = 0
    next_attempt_at: float = 0.0
    alive_since: float = 0.0


class PollerWatchdog:
    """Один процессный watchdog на все поллеры.

    `registry` — тот же dict, что `app.state.running_adapters` (мутируется
    на месте). `restart(bot_id, expected_task)` — async-callable, возвращает
    `started | failed | skipped`; в тестах подменяется фейком.
    """

    def __init__(
        self,
        *,
        registry: dict[Any, tuple[Any, asyncio.Task]],
        restart: Callable[[Any, asyncio.Task | None], Awaitable[str]],
        load_active_bot_ids: Callable[[], Awaitable[set[Any]]] | None = None,
        interval: float | None = None,
        initial_backoff: float | None = None,
        max_backoff: float | None = None,
        stable_after: float | None = None,
        dead_after: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._restart = restart
        self._load_active_bot_ids = load_active_bot_ids
        self._interval = float(
            interval if interval is not None else settings.poller_watchdog_interval_sec
        )
        self._initial_backoff = float(
            initial_backoff
            if initial_backoff is not None
            else settings.poller_restart_backoff_initial_sec
        )
        self._max_backoff = float(
            max_backoff
            if max_backoff is not None
            else settings.poller_restart_backoff_max_sec
        )
        self._stable_after = float(
            stable_after
            if stable_after is not None
            else settings.poller_restart_stable_sec
        )
        self._dead_after = int(
            dead_after if dead_after is not None else settings.poller_restart_dead_after
        )
        self._clock = clock
        self._states: dict[Any, _RestartState] = {}

    @property
    def states(self) -> dict[Any, _RestartState]:
        return self._states

    # ── основной цикл ────────────────────────────────────────────────────

    async def run(self) -> None:
        log.info(
            "watchdog.started",
            interval_sec=self._interval,
            initial_backoff_sec=self._initial_backoff,
            max_backoff_sec=self._max_backoff,
            stable_after_sec=self._stable_after,
            dead_after=self._dead_after,
        )
        try:
            while True:
                try:
                    await self.scan_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("watchdog.scan_error")
                await asyncio.sleep(self._interval)
        except asyncio.CancelledError:
            log.info("watchdog.stopped")
            raise

    async def scan_once(self) -> list[Any]:
        """Один проход. Возвращает bot_id, которые удалось перезапустить."""
        now = self._clock()
        restarted: list[Any] = []

        dead = self._collect_dead()
        dead_ids = {bot_id for bot_id, _task, _exc in dead}

        active_ids: set[Any] = set()
        if self._load_active_bot_ids is not None:
            try:
                active_ids = set(await self._load_active_bot_ids())
            except Exception:
                log.exception("watchdog.active_bots_load_failed")

        missing = [
            bot_id
            for bot_id in active_ids
            if bot_id not in self._registry and bot_id not in dead_ids
        ]

        # Живые: сбрасываем backoff после стабильной работы.
        for bot_id, (adapter, task) in list(self._registry.items()):
            if task.done():
                continue
            state = self._states.get(bot_id)
            if state is None or not state.attempts:
                continue
            alive_sec = now - state.alive_since
            if alive_sec >= self._stable_after:
                log.info(
                    "watchdog.bot_stable",
                    bot_id=str(bot_id),
                    attempts=state.attempts,
                    alive_sec=round(alive_sec, 1),
                )
                self._states.pop(bot_id, None)

        # Состояния ботов, которых больше нет и которые не active, не нужны.
        for bot_id in list(self._states):
            if bot_id not in self._registry and bot_id not in active_ids:
                self._states.pop(bot_id, None)

        candidates: list[tuple[Any, asyncio.Task | None, Any, str]] = [
            (bot_id, task, exc, "task_died") for bot_id, task, exc in dead
        ]
        candidates += [(bot_id, None, None, "missing") for bot_id in missing]

        for bot_id, task, exc, reason in candidates:
            state = self._states.get(bot_id)
            if state is not None and now < state.next_attempt_at:
                log.info(
                    "watchdog.restart_backoff",
                    bot_id=str(bot_id),
                    reason=reason,
                    attempts=state.attempts,
                    wait_sec=round(state.next_attempt_at - now, 1),
                )
                continue
            if exc is not None:
                log.error(
                    "watchdog.bot_dead_detected",
                    bot_id=str(bot_id),
                    reason=reason,
                    error=repr(exc),
                )

            try:
                outcome = await self._restart(bot_id, task)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watchdog.restart_error", bot_id=str(bot_id))
                outcome = FAILED

            if outcome == SKIPPED:
                log.info("watchdog.restart_skipped", bot_id=str(bot_id), reason=reason)
                continue

            state = self._states.setdefault(bot_id, _RestartState())
            state.attempts += 1
            state.alive_since = now
            backoff = min(
                self._initial_backoff * (2 ** (state.attempts - 1)),
                self._max_backoff,
            )
            state.next_attempt_at = now + backoff

            if outcome == STARTED:
                restarted.append(bot_id)
                log.warning(
                    "watchdog.bot_restarted",
                    bot_id=str(bot_id),
                    reason=reason,
                    attempts=state.attempts,
                    backoff_sec=backoff,
                    error=repr(exc) if exc is not None else None,
                )
            else:
                log.error(
                    "watchdog.bot_restart_failed",
                    bot_id=str(bot_id),
                    reason=reason,
                    attempts=state.attempts,
                    backoff_sec=backoff,
                )

            if state.attempts == self._dead_after:
                log.error(
                    "watchdog.bot_dead",
                    bot_id=str(bot_id),
                    attempts=state.attempts,
                    reason=reason,
                    error=repr(exc) if exc is not None else None,
                    hint="бот не поднимается после серии рестартов — нужен ручной разбор",
                )

        return restarted

    def _collect_dead(self) -> list[tuple[Any, asyncio.Task, Any]]:
        out: list[tuple[Any, asyncio.Task, Any]] = []
        for bot_id, (adapter, task) in list(self._registry.items()):
            if not task.done():
                continue
            try:
                exc = task.exception()
            except asyncio.CancelledError:
                # Намеренная остановка (ручная или shutdown) — не воскрешаем.
                log.info("watchdog.task_cancelled", bot_id=str(bot_id))
                continue
            except Exception as inner:  # pragma: no cover - защита от нестандартного Task
                exc = inner
            out.append((bot_id, task, exc))
        return out


# ── production-restarter ─────────────────────────────────────────────────


async def _load_active_bot_ids() -> set[Any]:
    async with AsyncSessionLocal() as s:
        rows = (
            await s.execute(select(Bot.id).where(Bot.status == BotStatus.active))
        ).scalars().all()
    return set(rows)


async def restart_bot_poller(
    app: Any, bot_id: Any, expected_task: asyncio.Task | None = None
) -> str:
    """Поднять поллер мёртвого/пропавшего бота. Идемпотентно.

    `expected_task` — задача, которую watchdog увидел мёртвой. Если в реестре
    уже другая запись (ручной reload/stop через API успел раньше) — выходим
    со `skipped`, чтобы не запустить второй polling-цикл.
    """
    running = getattr(app.state, "running_adapters", None)
    if running is None:
        return SKIPPED

    async with control_lock(app):
        current = running.get(bot_id)
        if expected_task is not None and (
            current is None or current[1] is not expected_task
        ):
            log.info("watchdog.restart_changed", bot_id=str(bot_id))
            return SKIPPED

        async with AsyncSessionLocal() as s:
            bot = (
                await s.execute(select(Bot).where(Bot.id == bot_id))
            ).scalar_one_or_none()
        if bot is None or bot.status != BotStatus.active or not bot.token_encrypted:
            log.info(
                "watchdog.bot_not_active",
                bot_id=str(bot_id),
                found=bot is not None,
                status=bot.status.value if bot is not None else None,
            )
            # Мёртвую запись неактивного бота держать в реестре незачем.
            if current is not None and current[1] is expected_task:
                running.pop(bot_id, None)
            return SKIPPED

        try:
            token = decrypt(bot.token_encrypted)
        except Exception as exc:
            log.error(
                "watchdog.token_decrypt_failed", bot_id=str(bot_id), error=str(exc)
            )
            return FAILED

        old = running.pop(bot_id, None)
        if old is not None:
            adapter, task = old
            try:
                await asyncio.wait_for(adapter.stop(), timeout=_OLD_STOP_TIMEOUT_SEC)
            except Exception as exc:
                log.warning(
                    "watchdog.old_stop_error", bot_id=str(bot_id), error=str(exc)
                )
            if task is not expected_task:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        from app.max_adapter import MaxAdapter  # отложенный импорт — тяжёлый модуль

        adapter = MaxAdapter(token=token, bot_external_id=bot.bot_external_id)
        task = asyncio.create_task(adapter.run(), name=f"max-polling-{bot_id}")
        running[bot_id] = (adapter, task)
        log.info(
            "watchdog.poller_started",
            bot_id=str(bot_id),
            name=bot.name,
            bot_external_id=bot.bot_external_id,
        )
        return STARTED


def build_watchdog(app: Any) -> PollerWatchdog:
    registry = getattr(app.state, "running_adapters", None)
    if registry is None:
        registry = {}
        app.state.running_adapters = registry
    return PollerWatchdog(
        registry=registry,
        restart=lambda bot_id, task: restart_bot_poller(app, bot_id, task),
        load_active_bot_ids=_load_active_bot_ids,
    )
