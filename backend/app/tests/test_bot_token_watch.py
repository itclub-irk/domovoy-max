"""Тесты сторожевого job'а аномалий токена бота.

Проверяем:
- webhook-подписка у бота → `security.bot_token_anomaly` в лог + audit;
- расхождение `bot_external_id` с `get_me().user_id` → алерт;
- расхождение `username` (без учёта регистра) → алерт, совпадение в разном
  регистре — тишина;
- чистый бот → ни лога-аномалии, ни audit;
- повторный проход в пределах cooldown → audit не дублируется (suppressed);
- ошибка MAX API (сеть/5xx) → без алерта.

БД, Redis и MAX-клиент — фейки, реальных соединений нет.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

pytest.importorskip("sqlalchemy")

from structlog.testing import capture_logs  # noqa: E402

from app.services import bot_token_watch as btw  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeScalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _FakeScalars(self._rows)


class _FakeSession:
    def __init__(self, rows):
        self._rows = rows
        self.stmts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return _FakeResult(self._rows)


class _FakeBotRow:
    def __init__(self, *, external_id=1, username="maxbot", token="enc"):
        self.id = uuid.uuid4()
        self.tenant_id = uuid.uuid4()
        self.name = "Домовой"
        self.bot_external_id = external_id
        self.username = username
        self.token_encrypted = token
        self.status = "active"


class _Me:
    def __init__(self, user_id=1, username="maxbot"):
        self.user_id = user_id
        self.username = username


class _Subscription:
    def __init__(self, url):
        self.url = url


class _Subscriptions:
    def __init__(self, urls=()):
        self.subscriptions = [_Subscription(u) for u in urls]


class _FakeBot:
    def __init__(self, me=None, subscriptions=None, error=None):
        self._me = me or _Me()
        self._subs = subscriptions or _Subscriptions()
        self._error = error
        self.closed = False

    async def get_me(self):
        if self._error is not None:
            raise self._error
        return self._me

    async def get_subscriptions(self):
        if self._error is not None:
            raise self._error
        return self._subs

    async def close_session(self):
        self.closed = True


class _FakeRedis:
    """Минимальная семантика `SET key val NX EX ttl`."""

    def __init__(self):
        self.keys: dict[str, str] = {}
        self.set_calls: list[tuple] = []

    async def set(self, key, value, *, nx=False, ex=None):
        self.set_calls.append((key, value, nx, ex))
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def aclose(self):
        return None


class _AuditSink:
    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return None


def _run_once(rows, bot, redis_client, audit):
    return asyncio.run(
        btw.run_once(
            session_factory=lambda: _FakeSession(rows),
            bot_factory=lambda token: bot,
            decrypt_fn=lambda value: value,
            audit_writer=audit,
            redis_client=redis_client,
        )
    )


def _events(logs, name):
    return [e for e in logs if e.get("event") == name]


# ── Кейсы ────────────────────────────────────────────────────────────────


def test_subscription_triggers_alert():
    row = _FakeBotRow()
    bot = _FakeBot(subscriptions=_Subscriptions(["https://max.ru/webhook"]))
    redis = _FakeRedis()
    audit = _AuditSink()

    with capture_logs() as logs:
        counters = _run_once([row], bot, redis, audit)

    assert counters == {"checked": 1, "anomalies": 1, "alerts": 1}
    assert _events(logs, btw.ALERT_ACTION)
    alert = _events(logs, btw.ALERT_ACTION)[0]
    assert "webhook_subscription" in alert["reasons"]
    assert alert["subscriptions"] == ["https://max.ru/webhook"]

    assert len(audit.calls) == 1
    assert audit.calls[0]["action"] == btw.ALERT_ACTION
    assert audit.calls[0]["target_id"] == str(row.id)
    assert bot.closed is True


def test_external_id_mismatch_triggers_alert():
    row = _FakeBotRow(external_id=111, username="maxbot")
    bot = _FakeBot(me=_Me(user_id=222, username="maxbot"))
    audit = _AuditSink()

    with capture_logs() as logs:
        counters = _run_once([row], bot, _FakeRedis(), audit)

    assert counters["alerts"] == 1
    alert = _events(logs, btw.ALERT_ACTION)[0]
    assert "identity_mismatch" in alert["reasons"]
    assert alert["expected_external_id"] == 111
    assert alert["actual_external_id"] == 222


def test_username_mismatch_triggers_alert():
    row = _FakeBotRow(external_id=1, username="maxbot")
    bot = _FakeBot(me=_Me(user_id=1, username="other_bot"))
    audit = _AuditSink()

    with capture_logs() as logs:
        counters = _run_once([row], bot, _FakeRedis(), audit)

    assert counters["alerts"] == 1
    alert = _events(logs, btw.ALERT_ACTION)[0]
    assert "username_mismatch" in alert["reasons"]


def test_username_case_insensitive_is_not_anomaly():
    row = _FakeBotRow(external_id=1, username="@MaxBot")
    bot = _FakeBot(me=_Me(user_id=1, username="maxbot"))
    audit = _AuditSink()

    with capture_logs() as logs:
        counters = _run_once([row], bot, _FakeRedis(), audit)

    assert counters == {"checked": 1, "anomalies": 0, "alerts": 0}
    assert not _events(logs, btw.ALERT_ACTION)
    assert audit.calls == []


def test_clean_bot_is_silent():
    row = _FakeBotRow()
    bot = _FakeBot()
    audit = _AuditSink()

    with capture_logs() as logs:
        counters = _run_once([row], bot, _FakeRedis(), audit)

    assert counters == {"checked": 1, "anomalies": 0, "alerts": 0}
    assert not _events(logs, btw.ALERT_ACTION)
    assert audit.calls == []


def test_repeat_alert_is_suppressed_by_cooldown():
    row = _FakeBotRow()
    redis = _FakeRedis()
    audit = _AuditSink()

    first_size = len(redis.keys)
    with capture_logs() as logs_first:
        first = _run_once(
            [row],
            _FakeBot(subscriptions=_Subscriptions(["https://max.ru/hook"])),
            redis,
            audit,
        )
    assert first_size == 0
    assert len(redis.keys) == 1
    assert first["alerts"] == 1

    with capture_logs() as logs_second:
        second = _run_once(
            [row],
            _FakeBot(subscriptions=_Subscriptions(["https://max.ru/hook"])),
            redis,
            audit,
        )

    assert second == {"checked": 1, "anomalies": 1, "alerts": 0}
    assert not _events(logs_second, btw.ALERT_ACTION)
    assert len(audit.calls) == 1
    assert redis.set_calls[0][3] == btw.settings.bot_token_watch_alert_cooldown_sec


def test_api_error_is_not_alerted():
    row = _FakeBotRow()
    bot = _FakeBot(error=RuntimeError("502 Bad Gateway"))
    audit = _AuditSink()

    with capture_logs() as logs:
        counters = _run_once([row], bot, _FakeRedis(), audit)

    assert counters == {"checked": 1, "anomalies": 0, "alerts": 0}
    assert not _events(logs, btw.ALERT_ACTION)
    assert audit.calls == []
    assert bot.closed is True
