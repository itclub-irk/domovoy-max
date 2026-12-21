"""Управление поллерами ботов на лету — без рестарта web.

Реестр запущенных адаптеров живёт в `app.state.running_adapters`
(`bot_id → (MaxAdapter, asyncio.Task)`), заполняется в `main.lifespan`.
Эти функции приводят рантайм-состояние конкретного бота к желаемому, чтобы
любые мутации через UI (`/bots`: создание, смена токена, статуса, удаление)
применялись немедленно.

Вызываются только из обработчиков FastAPI — тот же event loop, что и lifespan,
поэтому доступ к `running_adapters` без блокировок безопасен. Единственный
конкурент — watchdog поллеров (`services/poller_watchdog.py`), поэтому
мутации реестра проходят под общим `app.state.adapter_control_lock`.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog

from app.db.models.core import Bot, BotStatus

log = structlog.get_logger()

_LOCK_ATTR = "adapter_control_lock"


def control_lock(app: Any) -> asyncio.Lock:
    """Единая блокировка мутаций реестра адаптеров.

    API (`/bots`) и watchdog поллеров живут в одном event loop, но между
    `await` в `_stop_existing` успевают вклиниться: watchdog мог бы поднять
    новый поллер, а ручной reload затем перезаписать запись реестра —
    получился бы осиротевший (невидимый) polling-цикл. Лок создаётся лениво,
    чтобы не трогать lifespan ради одного объекта.
    """
    lock = getattr(app.state, _LOCK_ATTR, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(app.state, _LOCK_ATTR, lock)
    return lock


async def _stop_existing(running: dict, bot_id: Any) -> bool:
    """Снять текущий адаптер бота, если он поднят. True — если что-то остановили."""
    existing = running.pop(bot_id, None)
    if existing is None:
        return False
    adapter, task = existing
    try:
        await adapter.stop()
    except Exception as exc:
        log.warning("adapter_runtime.stop_error", bot_id=str(bot_id), error=str(exc))
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        # Задача могла уже завершиться с ошибкой (напр. битый старый токен) —
        # это ожидаемо, просто дочищаем.
        pass
    return True


async def reload_bot_adapter(app: Any, bot: Bot, token: str) -> bool:
    """Привести поллер бота в соответствие с его статусом/токеном на лету.

    `active` → (пере)запустить адаптер с `token`; иначе — остановить.
    Возвращает `True`, если состояние согласовано; `False` — если реестр
    недоступен (тогда вызывающему стоит залогировать проблему).
    """
    running = getattr(app.state, "running_adapters", None)
    if running is None:
        log.warning("adapter_runtime.no_registry", bot_id=str(bot.id))
        return False

    async with control_lock(app):
        await _stop_existing(running, bot.id)

        if bot.status != BotStatus.active:
            log.info("adapter_runtime.stopped", bot_id=str(bot.id), status=bot.status.value)
            return True

        from app.max_adapter import MaxAdapter  # отложенный импорт — тяжёлый модуль

        adapter = MaxAdapter(token=token, bot_external_id=bot.bot_external_id)
        task = asyncio.create_task(adapter.run(), name=f"max-polling-{bot.id}")
        running[bot.id] = (adapter, task)
    log.info(
        "adapter_runtime.started",
        bot_id=str(bot.id),
        name=bot.name,
        bot_external_id=bot.bot_external_id,
    )
    return True


async def stop_bot_adapter(app: Any, bot_id: Any) -> bool:
    """Безусловно остановить и снять поллер бота (для удаления записи).

    Возвращает `True`, если реестр доступен (даже когда снимать было нечего).
    """
    running = getattr(app.state, "running_adapters", None)
    if running is None:
        log.warning("adapter_runtime.no_registry", bot_id=str(bot_id))
        return False
    async with control_lock(app):
        await _stop_existing(running, bot_id)
    log.info("adapter_runtime.stopped", bot_id=str(bot_id), status="deleted")
    return True
