"""Тесты режимов триггеров экстренных служб.

Библиотек для лемм/нечёткого поиска (pymorphy*, rapidfuzz, python-Levenshtein)
в зависимостях нет, движок `emergency_db._LoadedTopic.match` исполняет только
``substring``. Чтобы оператор не создал «молча неработающий» триггер:

- API отклоняет ``match_mode`` != substring на создании и обновлении (400);
- сам матчер по-прежнему игнорирует lemma/fuzzy (они инертны, но с 400
  через API их не создать).

Без реальных БД/Redis: сессия — фейк, зависимости FastAPI подменяются
(как в test_login_throttle.py).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from app.api.v1.deps import (  # noqa: E402
    Principal,
    get_current_tenant,
    get_principal,
    get_session,
)
from app.db.models.core import UserRole  # noqa: E402
from app.db.models.emergency import MatchMode  # noqa: E402
from app.services.emergency_db import _LoadedTopic, _LoadedTrigger  # noqa: E402


class _EmptyResult:
    def scalar_one_or_none(self):
        return None


class _FakeSession:
    def __init__(self):
        self.executes = 0

    async def execute(self, stmt):
        self.executes += 1
        return _EmptyResult()


@pytest.fixture
def api_client():
    from fastapi.testclient import TestClient

    from app.main import app

    tid = uuid.uuid4()
    session = _FakeSession()

    async def _principal():
        return Principal(
            user_id=uuid.uuid4(), tenant_id=tid, role=UserRole.tenant_admin
        )

    async def _tenant():
        return SimpleNamespace(id=tid, slug="demo")

    async def _session():
        return session

    app.dependency_overrides[get_principal] = _principal
    app.dependency_overrides[get_current_tenant] = _tenant
    app.dependency_overrides[get_session] = _session
    try:
        yield TestClient(app), session
    finally:
        app.dependency_overrides.pop(get_principal, None)
        app.dependency_overrides.pop(get_current_tenant, None)
        app.dependency_overrides.pop(get_session, None)


# ── API: создание триггера ───────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["lemma", "fuzzy"])
def test_create_trigger_rejects_unsupported_mode(api_client, mode):
    client, session = api_client

    response = client.post(
        f"/api/v1/emergency/topics/{uuid.uuid4()}/triggers",
        json={"phrase": "течёт", "match_mode": mode},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "не поддерживается" in detail
    assert "substring" in detail
    assert session.executes == 0  # отклоняем до обращения к БД


def test_create_trigger_substring_passes_validation(api_client):
    client, session = api_client

    response = client.post(
        f"/api/v1/emergency/topics/{uuid.uuid4()}/triggers",
        json={"phrase": "течёт", "match_mode": "substring"},
    )

    # Тема не найдена — но это 404 из репозитория, т.е. валидация режима пройдена.
    assert response.status_code == 404
    assert session.executes == 1


def test_create_trigger_without_mode_defaults_to_substring(api_client):
    client, session = api_client

    response = client.post(
        f"/api/v1/emergency/topics/{uuid.uuid4()}/triggers",
        json={"phrase": "течёт"},
    )

    assert response.status_code == 404
    assert session.executes == 1


# ── API: обновление триггера ─────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["lemma", "fuzzy"])
def test_update_trigger_rejects_unsupported_mode(api_client, mode):
    client, session = api_client

    response = client.put(
        f"/api/v1/emergency/triggers/{uuid.uuid4()}",
        json={"match_mode": mode},
    )

    assert response.status_code == 400
    assert "не поддерживается" in response.json()["detail"]
    assert session.executes == 0


def test_update_trigger_substring_passes_validation(api_client):
    client, session = api_client

    response = client.put(
        f"/api/v1/emergency/triggers/{uuid.uuid4()}",
        json={"match_mode": "substring"},
    )

    assert response.status_code == 404  # Trigger not found — валидация пройдена
    assert session.executes == 1


# ── Матчер: не-substring режимы инертны ──────────────────────────────────


def _topic(*triggers: _LoadedTrigger) -> _LoadedTopic:
    return _LoadedTopic(
        id=uuid.uuid4(),
        name="Авария",
        response_template="Звоните {contact:ads}",
        priority=100,
        cooldown_seconds=600,
        time_window=None,
        triggers=triggers,
    )


def test_matcher_matches_substring_only():
    topic = _topic(
        _LoadedTrigger(phrase="течь", match_mode=MatchMode.lemma),
        _LoadedTrigger(phrase="авария", match_mode=MatchMode.fuzzy),
        _LoadedTrigger(phrase="прорыв", match_mode=MatchMode.substring),
    )

    assert topic.match("в подвале прорыв трубы") is not None
    assert topic.match("в подвале течь трубы") is None  # lemma не исполняется
    assert topic.match("аварийная ситуация") is None  # fuzzy не исполняется
