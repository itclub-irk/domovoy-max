"""Тесты watchdog поллеров (`services/poller_watchdog.py`).

Сценарии:
- мёртвая задача (exception / normal exit) перезапускается;
- живая не трогается;
- backoff экспоненциальный и блокирует рестарт до своего срока;
- backoff сбрасывается после стабильной работы;
- пропавший из реестра активный бот поднимается;
- после N неудач пишется error-событие `watchdog.bot_dead`;
- отменённая задача не воскрешается (ручной stop/shutdown);
- `restart_bot_poller` не дублирует поллер, если реестр уже изменился.

Без БД/сети: реестр и restarter — фейки (как в test_p2_region.py).
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("structlog")

from structlog.testing import capture_logs  # noqa: E402

from app.services import poller_watchdog as pw  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class _FakeTask:
    """Завершённая задача: `exception()` — как у настоящего asyncio.Task."""

    def __init__(self, exc: BaseException | None = None, cancelled: bool = False):
        self._exc = exc
        self._cancelled = cancelled
        self.cancel_called = False

    def done(self) -> bool:
        return True

    def exception(self):
        if self._cancelled:
            raise asyncio.CancelledError()
        return self._exc

    def cancel(self) -> None:
        self.cancel_called = True


class _AliveTask:
    def __init__(self):
        self.cancel_called = False

    def done(self) -> bool:
        return False

    def exception(self):  # pragma: no cover - watchdog не зовёт для живых
        raise AssertionError("exception() called for alive task")

    def cancel(self) -> None:
        self.cancel_called = True


def _run(coro):
    return asyncio.run(coro)


def _watchdog(registry, restart, clock, *, stable_after=300, dead_after=5, active=None):
    load = None
    if active is not None:
        async def load():  # noqa: F811
            return set(active)

    return pw.PollerWatchdog(
        registry=registry,
        restart=restart,
        load_active_bot_ids=load,
        interval=60,
        initial_backoff=30,
        max_backoff=300,
        stable_after=stable_after,
        dead_after=dead_after,
        clock=clock,
    )


# ── детект и рестарт ─────────────────────────────────────────────────────


def test_dead_task_is_restarted():
    dead = _FakeTask(RuntimeError("get_me_failed"))
    registry = {"bot-1": (object(), dead)}
    alive = _AliveTask()
    calls = []

    async def restart(bot_id, task):
        calls.append((bot_id, task))
        registry[bot_id] = (object(), alive)
        return pw.STARTED

    clock = _Clock()
    wd = _watchdog(registry, restart, clock)

    out = _run(wd.scan_once())

    assert out == ["bot-1"]
    assert calls == [("bot-1", dead)]
    assert registry["bot-1"][1] is alive
    state = wd.states["bot-1"]
    assert state.attempts == 1
    assert state.next_attempt_at == clock.t + 30


def test_task_exited_without_exception_is_restarted():
    dead = _FakeTask(None)  # run() вернулся без исключения — тоже поломка
    registry = {"bot-1": (object(), dead)}
    calls = []

    async def restart(bot_id, task):
        calls.append(bot_id)
        return pw.STARTED

    _run(_watchdog(registry, restart, _Clock()).scan_once())
    assert calls == ["bot-1"]


def test_alive_task_is_not_touched():
    registry = {"bot-1": (object(), _AliveTask())}

    async def restart(bot_id, task):  # pragma: no cover
        raise AssertionError("живой поллер трогать нельзя")

    out = _run(_watchdog(registry, restart, _Clock()).scan_once())
    assert out == []
    assert isinstance(registry["bot-1"][1], _AliveTask)


def test_cancelled_task_is_not_revived():
    dead = _FakeTask(None, cancelled=True)
    registry = {"bot-1": (object(), dead)}

    async def restart(bot_id, task):  # pragma: no cover
        raise AssertionError("отменённую задачу не воскрешаем")

    out = _run(_watchdog(registry, restart, _Clock()).scan_once())
    assert out == []
    assert "bot-1" in registry


# ── backoff ──────────────────────────────────────────────────────────────


def test_backoff_grows_and_blocks_until_due():
    clock = _Clock()
    first_dead = _FakeTask(RuntimeError("boom"))
    registry = {"bot-1": (object(), first_dead)}
    replacements = [_FakeTask(RuntimeError("boom2")), _FakeTask(RuntimeError("boom3"))]
    calls = []

    async def restart(bot_id, task):
        calls.append((bot_id, task))
        registry[bot_id] = (object(), replacements.pop(0))
        return pw.STARTED

    wd = _watchdog(registry, restart, clock)

    _run(wd.scan_once())  # рестарт #1 → backoff 30
    assert len(calls) == 1
    assert wd.states["bot-1"].next_attempt_at == clock.t + 30

    _run(wd.scan_once())  # задача снова мертва, но backoff не истёк
    assert len(calls) == 1

    clock.advance(31)
    _run(wd.scan_once())  # рестарт #2 → backoff 60
    assert len(calls) == 2
    assert wd.states["bot-1"].attempts == 2
    assert wd.states["bot-1"].next_attempt_at == clock.t + 60


def test_backoff_capped_at_max():
    clock = _Clock()
    registry = {"bot-1": (object(), _FakeTask(RuntimeError("boom")))}

    async def restart(bot_id, task):
        registry[bot_id] = (object(), _FakeTask(RuntimeError("boom")))
        return pw.STARTED

    wd = _watchdog(registry, restart, clock)
    for _ in range(6):
        _run(wd.scan_once())
        clock.advance(1000)

    # 30, 60, 120, 240 → потолок 300
    assert wd.states["bot-1"].attempts == 6
    assert wd.states["bot-1"].next_attempt_at <= clock.t + 300


def test_backoff_resets_after_stable_run():
    clock = _Clock()
    registry = {"bot-1": (object(), _FakeTask(RuntimeError("boom")))}
    alive = _AliveTask()

    async def restart(bot_id, task):
        registry[bot_id] = (object(), alive)
        return pw.STARTED

    wd = _watchdog(registry, restart, clock, stable_after=300)
    _run(wd.scan_once())
    assert wd.states["bot-1"].attempts == 1

    clock.advance(299)
    _run(wd.scan_once())
    assert "bot-1" in wd.states  # ещё не стабилен

    clock.advance(2)
    _run(wd.scan_once())
    assert "bot-1" not in wd.states


# ── пропавшие и алерт ───────────────────────────────────────────────────


def test_missing_active_bot_is_started():
    registry: dict = {}
    calls = []

    async def restart(bot_id, task):
        calls.append((bot_id, task))
        registry[bot_id] = (object(), _AliveTask())
        return pw.STARTED

    out = _run(_watchdog(registry, restart, _Clock(), active={"bot-9"}).scan_once())
    assert out == ["bot-9"]
    assert calls == [("bot-9", None)]


def test_skipped_outcome_is_not_counted_as_attempt():
    registry = {"bot-1": (object(), _FakeTask(RuntimeError("boom")))}

    async def restart(bot_id, task):
        return pw.SKIPPED

    wd = _watchdog(registry, restart, _Clock())
    _run(wd.scan_once())
    assert "bot-1" not in wd.states


def test_dead_alert_after_threshold():
    clock = _Clock()
    registry = {"bot-1": (object(), _FakeTask(RuntimeError("boom")))}

    async def restart(bot_id, task):
        return pw.FAILED

    wd = _watchdog(registry, restart, clock, dead_after=3)
    with capture_logs() as logs:
        for _ in range(3):
            _run(wd.scan_once())
            clock.advance(1000)

    events = [e["event"] for e in logs]
    assert events.count("watchdog.bot_dead") == 1
    assert wd.states["bot-1"].attempts == 3
    dead_log = next(e for e in logs if e["event"] == "watchdog.bot_dead")
    assert dead_log["bot_id"] == "bot-1"
    assert dead_log["attempts"] == 3


def test_restart_exception_does_not_kill_scan():
    registry = {"bot-1": (object(), _FakeTask(RuntimeError("boom"))), "bot-2": (object(), _AliveTask())}

    async def restart(bot_id, task):
        raise RuntimeError("db down")

    wd = _watchdog(registry, restart, _Clock())
    out = _run(wd.scan_once())  # не падает
    assert out == []
    assert wd.states["bot-1"].attempts == 1


# ── цикл и идемпотентность ───────────────────────────────────────────────


def test_run_loop_stops_on_cancel():
    registry: dict = {}

    async def restart(bot_id, task):  # pragma: no cover
        return pw.STARTED

    async def scenario():
        wd = pw.PollerWatchdog(
            registry=registry, restart=restart, interval=0.01, clock=_Clock()
        )
        task = asyncio.create_task(wd.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(scenario())


def test_restart_bot_poller_skips_when_registry_changed():
    class _State:
        running_adapters: dict = {}

    class _App:
        state = _State()

    other_task = _AliveTask()
    _App.state.running_adapters = {"bot-1": (object(), other_task)}

    stale = _FakeTask(RuntimeError("boom"))
    out = _run(pw.restart_bot_poller(_App(), "bot-1", stale))
    assert out == pw.SKIPPED
    # реестр не тронут — ручной reload успел раньше watchdog'а
    assert _App.state.running_adapters["bot-1"][1] is other_task


def test_restart_bot_poller_skips_without_registry():
    class _State:
        running_adapters = None

    class _App:
        state = _State()

    assert _run(pw.restart_bot_poller(_App(), "bot-1", None)) == pw.SKIPPED


def test_restart_bot_poller_replaces_dead_adapter(monkeypatch):
    from app.db.models.core import BotStatus

    class _OldAdapter:
        def __init__(self):
            self.stopped = False

        async def stop(self):
            self.stopped = True

    class _NewAdapter:
        def __init__(self, token, bot_external_id=None):
            self.token = token
            self.bot_external_id = bot_external_id
            self.stopped = False

        async def run(self):
            await asyncio.sleep(3600)

        async def stop(self):
            self.stopped = True

    class _BotRow:
        id = "bot-1"
        name = "Test bot"
        status = BotStatus.active
        token_encrypted = "enc"
        bot_external_id = 42

    class _Result:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    class _Session:
        async def execute(self, stmt):
            return _Result(_BotRow())

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    import app.max_adapter as max_adapter_module

    monkeypatch.setattr(max_adapter_module, "MaxAdapter", _NewAdapter)
    monkeypatch.setattr(pw, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(pw, "decrypt", lambda value: "plain-token")

    class _State:
        running_adapters: dict = {}

    class _App:
        state = _State()

    dead = _FakeTask(RuntimeError("boom"))
    old = _OldAdapter()
    _App.state.running_adapters = {"bot-1": (old, dead)}

    async def scenario():
        out = await pw.restart_bot_poller(_App(), "bot-1", dead)
        adapter, task = _App.state.running_adapters["bot-1"]
        assert isinstance(adapter, _NewAdapter)
        assert adapter.token == "plain-token"
        assert adapter.bot_external_id == 42
        assert task is not dead
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return out

    assert _run(scenario()) == pw.STARTED
    assert old.stopped is True

