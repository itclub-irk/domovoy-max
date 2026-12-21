"""Единое правило «активный мут» — для UI, unblock-бота и дашборда.

Активен = `mute_until > now` ИЛИ (`mute_until IS NULL` И `level > 0`).

Кодирование состояний без миграции схемы:
- бессрочный мут: `mute_until IS NULL`, `level >= 1`;
- снятый/не применявшийся: `mute_until IS NULL`, `level = 0` (release сбрасывает level).

Внимание: `level > 0` при `mute_until IS NULL` — маркер. Автоматическая шкала
не должна оставлять его на warn/ban без действующего мута (см. `record_and_sanction`).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_
from sqlalchemy.sql.elements import ColumnElement

from app.db.models.moderation import MuteState

RELEASED_LEVEL = 0
INDEFINITE_LEVEL = 1


def active_mute_clause(now: datetime) -> ColumnElement[bool]:
    """SQL-условие «мут активен» на момент `now`."""
    return or_(
        and_(MuteState.mute_until.is_not(None), MuteState.mute_until > now),
        and_(MuteState.mute_until.is_(None), MuteState.level > RELEASED_LEVEL),
    )
