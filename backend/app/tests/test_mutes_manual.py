"""Тесты ручной блокировки участника (спам/реклама): POST /moderation/mutes/apply и /kick.

Проверяем без БД:
- регистрацию маршрутов на роутере модерации;
- логику `apply_manual_mute` на замоканной AsyncSession: создание MuteState,
  расчёт mute_until (срочный/бессрочный), счётчики нарушений не трогаем.

Зависимости (sqlalchemy/asyncpg) есть только в окружении бэкенда —
локально тесты пропускаются через importorskip, как в test_moderation.py.
Асинхронные кейсы гоняются через asyncio.run — pytest-asyncio в проекте нет.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.api.v1 import moderation as mod_api  # noqa: E402
from app.services.moderation_db import apply_manual_mute  # noqa: E402


# ── Регистрация маршрутов ────────────────────────────────────────────────

def test_mutes_apply_and_kick_routes_registered() -> None:
    routes = {(r.path, tuple(sorted(r.methods))) for r in mod_api.router.routes}
    assert ("/moderation/mutes/apply", ("POST",)) in routes
    assert ("/moderation/mutes/kick", ("POST",)) in routes
    assert ("/moderation/chats/{chat_id}/members", ("GET",)) in routes


def test_apply_schema_allows_indefinite() -> None:
    m = mod_api.MuteApply(chat_id=uuid.uuid4(), external_user_id=123)
    assert m.duration_minutes is None  # None = бессрочно


# ── Маппер участников чата (подборщик для ручной блокировки) ──────────────


def _fake_member(**kw) -> SimpleNamespace:
    base = dict(
        user_id=42, first_name="Иван", last_name="Петров", username="ivan_p",
        is_admin=False, is_owner=False, is_bot=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_member_out_full_name() -> None:
    m = mod_api._member_out(_fake_member())
    assert m.user_id == 42
    assert m.name == "Иван Петров"
    assert m.username == "ivan_p"
    assert not m.is_admin and not m.is_bot


def test_member_out_owner_counts_as_admin_and_empty_name() -> None:
    m = mod_api._member_out(_fake_member(first_name="", last_name="", username=None, is_owner=True))
    assert m.name is None
    assert m.username is None
    assert m.is_admin  # владелец = админ для UI-бейджа


def test_member_matches_q() -> None:
    m = mod_api._member_out(_fake_member())
    assert mod_api._member_matches_q(m, "иван")
    assert mod_api._member_matches_q(m, "@ivan")
    assert mod_api._member_matches_q(m, "42")
    assert mod_api._member_matches_q(m, "")      # пустой запрос = все
    assert not mod_api._member_matches_q(m, "сидоров")


# ── apply_manual_mute на замоканной сессии ────────────────────────────────


def _mock_session(existing=None) -> AsyncMock:
    session = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = existing
    session.execute.return_value = result
    return session


def test_manual_mute_creates_state_with_duration() -> None:
    async def _run():
        session = _mock_session(existing=None)
        tenant_id, chat_id = uuid.uuid4(), uuid.uuid4()

        before = datetime.now(tz=timezone.utc)
        mute = await apply_manual_mute(
            session,
            tenant_id=tenant_id,
            chat_id=chat_id,
            external_user_id=777,
            duration_minutes=60,
            reason="рекламная рассылка",
            actor_user_id=None,
        )

        assert mute.tenant_id == tenant_id
        assert mute.chat_id == chat_id
        assert mute.external_user_id == 777
        assert mute.mute_until is not None
        assert before + timedelta(minutes=60) <= mute.mute_until
        assert mute.mute_until <= datetime.now(tz=timezone.utc) + timedelta(minutes=60)
        session.add.assert_called()  # MuteState + AuditLog

    asyncio.run(_run())


def test_manual_mute_indefinite_sets_null_until() -> None:
    async def _run():
        session = _mock_session(existing=None)
        mute = await apply_manual_mute(
            session,
            tenant_id=uuid.uuid4(),
            chat_id=uuid.uuid4(),
            external_user_id=777,
            duration_minutes=None,
            reason=None,
            actor_user_id=None,
            audit_action="member.kick",
        )
        assert mute.mute_until is None  # бессрочно — до ручного снятия

    asyncio.run(_run())


def test_manual_mute_keeps_counters_of_existing_state() -> None:
    async def _run():
        from app.db.models.moderation import MuteState

        existing = MuteState(
            tenant_id=uuid.uuid4(), chat_id=uuid.uuid4(), external_user_id=777,
            level=3, lifetime_count=5, month_count=2, week_count=1,
        )
        session = _mock_session(existing=existing)
        mute = await apply_manual_mute(
            session,
            tenant_id=existing.tenant_id,
            chat_id=existing.chat_id,
            external_user_id=777,
            duration_minutes=720,
            reason="spam",
            actor_user_id=None,
        )
        # Ручная блокировка — не нарушение по шкале: счётчики и уровень не трогаем
        assert mute is existing
        assert mute.lifetime_count == 5
        assert mute.month_count == 2
        assert mute.level == 3
        assert mute.mute_until is not None

    asyncio.run(_run())
