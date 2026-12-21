"""Недельный период санкций: якорь `week_anchor` и сброс `week_count`.

До фикса `week_count` только инкрементировался (в коде была пометка
«упрощение») — при `period=week` шкала санкций фактически становилась
пожизненной. Теперь у счётчика есть якорь ISO-недели по образцу
`month_anchor`; `lifetime_count` не сбрасывается, `month_count` живёт по
календарному месяцу.

Без БД: проверяем чистую логику `roll_period_counters` / `bump_counters`,
которую вызывает `record_and_sanction` (как test_moderation.py для фильтра).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.db.models.moderation import CounterPeriod, MuteState  # noqa: E402
from app.services.moderation_db import (  # noqa: E402
    _count_for_period,
    bump_counters,
    iso_week_anchor,
    roll_period_counters,
)

TENANT = uuid.uuid4()
CHAT = uuid.uuid4()
USER = 501


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def _mute(**kwargs) -> MuteState:
    base = {
        "tenant_id": TENANT, "chat_id": CHAT, "external_user_id": USER,
        "lifetime_count": 0, "month_count": 0, "week_count": 0,
    }
    base.update(kwargs)
    return MuteState(**base)


def test_iso_week_anchor_uses_iso_year():
    assert iso_week_anchor(_ts("2026-12-08")) == "2026-W50"
    # 2027-01-01 — пятница недели 53 2026-го (ISO-год ≠ календарный).
    assert iso_week_anchor(_ts("2027-01-01")) == "2026-W53"
    assert iso_week_anchor(_ts("2027-01-04")) == "2027-W01"


def test_week_count_kept_within_same_iso_week():
    mute = _mute(week_count=3, week_anchor="2026-W49", month_count=1, month_anchor="2026-12")
    roll_period_counters(mute, _ts("2026-12-06"))  # воскресенье, всё ещё W49
    assert mute.week_count == 3
    assert mute.week_anchor == "2026-W49"


def test_week_count_resets_on_iso_week_boundary():
    mute = _mute(
        week_count=4, week_anchor="2026-W49",
        month_count=2, month_anchor="2026-12",
        lifetime_count=5,
    )
    bump_counters(mute, _ts("2026-12-07"))  # понедельник, уже W50
    assert mute.week_anchor == "2026-W50"
    assert mute.week_count == 1  # сброс + текущее нарушение
    # Первое нарушение новой недели — снова 1-я ступень шкалы.
    assert _count_for_period(mute, CounterPeriod.week) == 1
    assert mute.month_count == 3
    assert mute.lifetime_count == 6


def test_week_scale_grows_inside_one_week():
    mute = _mute(week_count=0, week_anchor="2026-W50")
    for _ in range(3):
        bump_counters(mute, _ts("2026-12-09"))
    assert _count_for_period(mute, CounterPeriod.week) == 3


def test_week_anchor_does_not_reset_across_calendar_year():
    mute = _mute(week_count=2, week_anchor="2026-W53")
    roll_period_counters(mute, _ts("2027-01-01"))  # Новый год, но та же W53
    assert mute.week_count == 2
    assert mute.week_anchor == "2026-W53"


def test_month_reset_keeps_same_iso_week():
    # 2026-11-30 (пн) и 2026-12-01 (вт) — разные месяцы, одна ISO-неделя W49.
    mute = _mute(
        month_count=3, month_anchor="2026-11",
        week_count=2, week_anchor="2026-W49",
    )
    roll_period_counters(mute, _ts("2026-12-01"))
    assert mute.month_count == 0
    assert mute.month_anchor == "2026-12"
    assert mute.week_count == 2
    assert mute.week_anchor == "2026-W49"


def test_week_reset_does_not_touch_month_or_lifetime():
    mute = _mute(
        month_count=2, month_anchor="2026-12",
        week_count=3, week_anchor="2026-W49",
        lifetime_count=9,
    )
    roll_period_counters(mute, _ts("2026-12-07"))
    assert mute.week_count == 0
    assert mute.month_count == 2
    assert mute.lifetime_count == 9


def test_legacy_row_without_anchor_starts_fresh_week():
    # Окно совместимости: у старых строк week_anchor = NULL.
    mute = _mute(week_count=5, week_anchor=None)
    roll_period_counters(mute, _ts("2026-12-08"))
    assert mute.week_count == 0
    assert mute.week_anchor == "2026-W50"
