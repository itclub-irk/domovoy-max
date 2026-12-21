"""Гонки вставок при auto-register: Chat и MuteState.

Два параллельных события могут одновременно не найти строку и оба пойти
на INSERT. Уникальные индексы (`uq_chats_bot_extid`, `uq_mute_chat_user`)
не дают создать дубль, но проигравший должен не упасть, а перечитать
строку победителя.

Тесты работают на фейковой сессии — проверяется именно ветка перечитывания
(rowcount/returning = пусто, повторный select отдаёт чужую строку).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.db.models.core import Chat  # noqa: E402
from app.services import routing  # noqa: E402
from app.services.moderation_db import (  # noqa: E402
    _get_or_create_mute_state,
    iso_week_anchor,
)

TENANT = uuid.uuid4()
BOT = uuid.uuid4()
CHAT = uuid.uuid4()
EXT_CHAT = 4242
USER = 777
NOW = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)


class _Result:
    """Минимальный результат `session.execute`."""

    def __init__(self, *, one=None, one_or_none=None) -> None:
        self._one = one
        self._one_or_none = one_or_none

    def scalar_one(self):
        return self._one

    def scalar_one_or_none(self):
        return self._one_or_none


class _Nested:
    """Savepoint-подмена: считает rollback/commit."""

    def __init__(self, owner) -> None:
        self._owner = owner

    async def rollback(self) -> None:
        self._owner.rolled_back += 1

    async def commit(self) -> None:
        self._owner.committed += 1


class _MuteRaceSession:
    def __init__(self, results, *, fail_flush: bool) -> None:
        self._results = list(results)
        self._fail_flush = fail_flush
        self.added: list[object] = []
        self.executed = 0
        self.rolled_back = 0
        self.committed = 0

    async def execute(self, stmt):
        self.executed += 1
        return self._results.pop(0)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        if self._fail_flush:
            self._fail_flush = False
            raise IntegrityError(
                "INSERT INTO mute_state ...", {}, Exception("uq_mute_chat_user")
            )

    async def begin_nested(self):
        return _Nested(self)


# ── MuteState ────────────────────────────────────────────────────────────


def test_mute_state_race_returns_existing_row() -> None:
    existing = object()
    session = _MuteRaceSession(
        [
            _Result(one_or_none=None),
            _Result(one=existing),
        ],
        fail_flush=True,
    )

    mute = asyncio.run(
        _get_or_create_mute_state(
            session,
            tenant_id=TENANT,
            chat_id=CHAT,
            external_user_id=USER,
            now=NOW,
        )
    )

    assert mute is existing
    assert session.executed == 2
    assert len(session.added) == 1
    assert session.rolled_back == 1
    assert session.committed == 0


def test_mute_state_created_when_insert_wins() -> None:
    session = _MuteRaceSession([_Result(one_or_none=None)], fail_flush=False)

    mute = asyncio.run(
        _get_or_create_mute_state(
            session,
            tenant_id=TENANT,
            chat_id=CHAT,
            external_user_id=USER,
            now=NOW,
        )
    )

    assert mute.tenant_id == TENANT
    assert mute.chat_id == CHAT
    assert mute.external_user_id == USER
    assert mute.month_anchor == NOW.strftime("%Y-%m")
    assert mute.week_anchor == iso_week_anchor(NOW)
    assert session.executed == 1
    assert len(session.added) == 1
    assert session.committed == 1
    assert session.rolled_back == 0


def test_mute_state_returns_cached_row_without_insert() -> None:
    existing = object()
    session = _MuteRaceSession([_Result(one_or_none=existing)], fail_flush=True)

    mute = asyncio.run(
        _get_or_create_mute_state(
            session,
            tenant_id=TENANT,
            chat_id=CHAT,
            external_user_id=USER,
            now=NOW,
        )
    )

    assert mute is existing
    assert session.executed == 1
    assert session.added == []
    assert session.rolled_back == 0


# ── Chat (RouteResolver.resolve) ─────────────────────────────────────────


class _RouterSession:
    """Подмена AsyncSession: контекстный менеджер + begin() + execute."""

    def __init__(self, results) -> None:
        self._results = list(results)
        self.executed = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False

    def begin(self):
        return self

    async def execute(self, stmt):
        self.executed += 1
        return self._results.pop(0)


def _chat(*, title: str | None, chat_id: uuid.UUID | None = None) -> Chat:
    return Chat(
        id=chat_id or uuid.uuid4(),
        tenant_id=TENANT,
        bot_id=BOT,
        external_chat_id=EXT_CHAT,
        chat_type="chat",
        title=title,
        is_active=True,
        status="pending",
    )


def _resolver() -> routing.RouteResolver:
    resolver = routing.RouteResolver(bot_external_id=1)
    resolver._tenant_id = TENANT
    resolver._bot_id = BOT
    return resolver


def test_chat_race_reloads_existing_row(monkeypatch) -> None:
    existing = _chat(title="старое")
    session = _RouterSession(
        [
            _Result(one_or_none=None),
            _Result(one_or_none=None),
            _Result(one=existing),
        ]
    )
    monkeypatch.setattr(routing, "AsyncSessionLocal", lambda: session)

    route = asyncio.run(
        _resolver().resolve(external_chat_id=EXT_CHAT, chat_type="chat", title="новое")
    )

    assert route.chat_id == existing.id
    assert route.title == "новое"
    assert session.executed == 3


def test_chat_insert_winner_keeps_inserted_title(monkeypatch) -> None:
    new_id = uuid.uuid4()
    created = _chat(title="старое", chat_id=new_id)
    session = _RouterSession(
        [
            _Result(one_or_none=None),
            _Result(one_or_none=new_id),
            _Result(one=created),
        ]
    )
    monkeypatch.setattr(routing, "AsyncSessionLocal", lambda: session)

    route = asyncio.run(
        _resolver().resolve(external_chat_id=EXT_CHAT, chat_type="chat", title="новое")
    )

    assert route.chat_id == new_id
    # Ветка «created» не переписывает title: строка вставлена с нашим title.
    assert route.title == "старое"
    assert session.executed == 3


def test_chat_found_updates_title_only_when_changed(monkeypatch) -> None:
    existing = _chat(title="старое")
    session = _RouterSession([_Result(one_or_none=existing)])
    monkeypatch.setattr(routing, "AsyncSessionLocal", lambda: session)

    route = asyncio.run(_resolver().resolve(external_chat_id=EXT_CHAT, chat_type="chat"))

    assert route.chat_id == existing.id
    assert route.title == "старое"
    assert session.executed == 1
