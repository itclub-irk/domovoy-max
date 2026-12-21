"""Тесты P2-бэклога трека «Служба ЖКХ ИО»:

- join_requests: триггеры, FSM-диалог (ФИО → основание → адрес), отмена,
  подбор чата по адресу (match_chat).
- admins_promotion: справочник прав, валидация ключей.
- uk_representatives: классификация ошибок MAX API, набор прав представителя.

Без реальной БД/Redis: Redis — in-memory stub, сессии — фейки
(как в test_joinspam.py). Асинхронные кейсы — через asyncio.run.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.services import admins_promotion, join_requests, uk_representatives  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeRedis:
    """In-memory stub get/set/delete для FSM."""

    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def delete(self, key):
        self.store.pop(key, None)


class _FakeResult:
    def __init__(self, scalars: list):
        self._scalars = list(scalars)

    def scalars(self):
        return self

    def all(self):
        return list(self._scalars)

    def scalar_one(self):
        return self._scalars.pop(0) if self._scalars else 0


class _FakeSession:
    def __init__(self, scalars: list):
        self._result = _FakeResult(scalars)

    async def execute(self, stmt):
        return self._result

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


# ── join_requests: триггеры ──────────────────────────────────────────────


def test_join_trigger_positive():
    assert join_requests.is_join_request_trigger("хочу в чат дома")
    assert join_requests.is_join_request_trigger("Вступить в чат")
    assert join_requests.is_join_request_trigger("добавьте в чат пожалуйста")


def test_join_trigger_negative():
    assert not join_requests.is_join_request_trigger("разблокируйте меня")
    assert not join_requests.is_join_request_trigger("привет")
    assert not join_requests.is_join_request_trigger(None)
    assert not join_requests.is_join_request_trigger("")


# ── join_requests: FSM ───────────────────────────────────────────────────


def _run(coro):
    return asyncio.run(coro)


def _dm_args(redis):
    return dict(
        tenant_id=uuid.uuid4(),
        bot_id=uuid.uuid4(),
        external_user_id=12345,
        external_chat_id_dm=-999,
        account_name="Иван Иванов",
    )


def test_fsm_not_in_flow_returns_none():
    redis = _FakeRedis()
    reply = _run(join_requests.handle_dm(redis, **_dm_args(redis), text="просто сообщение"))
    assert reply is None


def test_fsm_start_asks_fullname(monkeypatch):
    redis = _FakeRedis()
    # pending count = 0
    monkeypatch.setattr(join_requests, "AsyncSessionLocal", lambda: _FakeSession([0]))
    reply = _run(join_requests.handle_dm(redis, **_dm_args(redis), text="вступить в чат"))
    assert reply is not None and "ФИО" in reply
    # состояние сохранилось
    key = next(iter(redis.store))
    assert json.loads(redis.store[key])["step"] == "fullname"


def test_fsm_fullname_validation(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(join_requests, "AsyncSessionLocal", lambda: _FakeSession([0]))
    args = _dm_args(redis)
    _run(join_requests.handle_dm(redis, **args, text="вступить в чат"))
    reply = _run(join_requests.handle_dm(redis, **args, text="Иван"))
    assert reply is not None and "полностью" in reply


def test_fsm_cancel(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(join_requests, "AsyncSessionLocal", lambda: _FakeSession([0]))
    args = _dm_args(redis)
    _run(join_requests.handle_dm(redis, **args, text="вступить в чат"))
    reply = _run(join_requests.handle_dm(redis, **args, text="отмена"))
    assert reply is not None and "отменена" in reply
    assert redis.store == {}
    # после отмены обычный текст снова не наш
    assert _run(join_requests.handle_dm(redis, **args, text="ещё текст")) is None


def test_fsm_full_flow_creates_request(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr(join_requests, "AsyncSessionLocal", lambda: _FakeSession([0]))
    created: dict = {}

    async def fake_create(**kwargs):
        created.update(kwargs)
        return uuid.uuid4(), "Дом 5 по Лермонтова"

    async def fake_notify(**kwargs):
        return None

    monkeypatch.setattr(join_requests, "_create_request", fake_create)
    monkeypatch.setattr(join_requests, "_notify_admins", fake_notify)

    args = _dm_args(redis)
    r1 = _run(join_requests.handle_dm(redis, **args, text="вступить в чат дома"))
    assert "ФИО" in r1
    r2 = _run(join_requests.handle_dm(redis, **args, text="Петров Пётр Петрович"))
    assert "основание" in r2.lower()
    r3 = _run(join_requests.handle_dm(redis, **args, text="собственник кв. 12"))
    assert "адрес" in r3.lower()
    r4 = _run(join_requests.handle_dm(redis, **args, text="Примерск, Лермонтова 5"))
    assert "отправлена оператору" in r4
    assert "Дом 5 по Лермонтова" in r4
    assert created["full_name"] == "Петров Пётр Петрович"
    assert created["reason"] == "собственник кв. 12"
    assert created["address"] == "Примерск, Лермонтова 5"
    assert redis.store == {}


# ── join_requests: match_chat ────────────────────────────────────────────


class _Chat:
    def __init__(self, title=None, geo_address=None):
        self.title = title
        self.geo_address = geo_address


def test_match_chat_by_street_and_number():
    chats = [
        _Chat(title="Дом 10 по Байкальской", geo_address="Примерск, Байкальская 10"),
        _Chat(title="Дом 5 по Лермонтова", geo_address="Примерск, Лермонтова 5"),
    ]
    session = _FakeSession(chats)
    matched = _run(join_requests.match_chat(
        session, tenant_id=uuid.uuid4(), address="Лермонтова 5"
    ))
    assert matched is chats[1]


def test_match_chat_no_match_returns_none():
    chats = [_Chat(title="Дом 10 по Байкальской", geo_address=None)]
    session = _FakeSession(chats)
    matched = _run(join_requests.match_chat(
        session, tenant_id=uuid.uuid4(), address="Совершенно иная улица 77"
    ))
    assert matched is None


# ── admins_promotion ─────────────────────────────────────────────────────


def test_validate_permissions_ok():
    assert admins_promotion.validate_permissions(["write", "pin_message"]) == ["write", "pin_message"]


def test_validate_permissions_unknown():
    with pytest.raises(ValueError, match="Неизвестные права"):
        admins_promotion.validate_permissions(["fly_to_moon"])


def test_validate_permissions_empty():
    with pytest.raises(ValueError):
        admins_promotion.validate_permissions([])


def test_presets_known_keys():
    for preset in admins_promotion.PERMISSION_PRESETS.values():
        for p in preset["permissions"]:
            assert p in admins_promotion.AVAILABLE_PERMISSIONS


# ── uk_representatives ───────────────────────────────────────────────────


def test_ukrep_permissions_are_valid_chat_permissions():
    from maxapi.enums.chat_permission import ChatPermission
    for p in uk_representatives.REPRESENTATIVE_PERMISSIONS:
        assert ChatPermission(p) is not None


def test_ukrep_classify_error():
    assert "не найден" in uk_representatives._classify_error(Exception("user not found"))
    assert "заблокировал" in uk_representatives._classify_error(Exception("blocked by user"))
    assert "приватности" in uk_representatives._classify_error(Exception("privacy settings"))
    assert "MAX API" in uk_representatives._classify_error(Exception("something else"))


def test_chat_admin_builder():
    admin = uk_representatives._chat_admin(42, ["write", "pin_message"])
    assert admin.user_id == 42
    assert len(admin.permissions) == 2


# ── API smoke: маршруты зарегистрированы ─────────────────────────────────


def test_p2_routes_registered():
    from app.main import app
    paths = set(app.openapi()["paths"])
    for expected in (
        "/api/v1/region/uk-representatives",
        "/api/v1/region/uk-representatives/import",
        "/api/v1/region/uk-representatives/sync",
        "/api/v1/region/admins/permissions",
        "/api/v1/region/admins/promote",
        "/api/v1/region/join-requests",
        "/api/v1/region/join-requests/{request_id}/approve",
        "/api/v1/region/join-requests/{request_id}/reject",
    ):
        assert expected in paths, expected
