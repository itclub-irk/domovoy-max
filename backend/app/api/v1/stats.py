"""Аналитика и дашборд тенанта (M1): GET /stats/overview, GET /stats/series.

Читаем снапшоты `stats_daily` (пишет `app/services/stats_agg.py`). Сегодняшний
день снапшота ещё не имеет — его считаем на лету из «живых» таблиц, но в БД
из GET не пишем: запись — задача суточного цикла.

Окна:
- `/overview?days=N` — N календарных дней UTC, включая сегодня; `prev` —
  предыдущие N дней (для дельты);
- `/series` — либо `days=N`, либо явный `date_from`/`date_to`.

Метрики-потоки (`new_chats`, нарушения, санкции, рассылки) суммируются за
окно, метрики-состояния (`active_chats`, `bots_online`, `chats_with_admin`,
`coverage_ratio`) берутся последним значением окна.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select

from app.api.v1.deps import Principal, SessionDep, ViewerDep
from app.db.models.core import Tenant, UserRole
from app.db.models.stats import StatsDaily
from app.services import stats_agg

router = APIRouter(prefix="/stats", tags=["stats"])


# ─── Схемы ответа ────────────────────────────────────────────────────────


class TenantInfo(BaseModel):
    id: uuid.UUID
    slug: str
    name: str


class PeriodInfo(BaseModel):
    days: int
    date_from: date
    date_to: date
    timezone: str = "UTC"


class CardValue(BaseModel):
    metric: str
    label: str
    aggregation: str  # sum | last
    value: float
    prev: float
    delta: float
    delta_pct: float | None  # None, если prev == 0


class OverviewSeriesPoint(BaseModel):
    date: date
    values: dict[str, float]


class OverviewSeries(BaseModel):
    key: str
    metrics: list[str]
    points: list[OverviewSeriesPoint]


class OverviewResponse(BaseModel):
    tenant: TenantInfo
    period: PeriodInfo
    cards: list[CardValue]
    series: list[OverviewSeries]


class SeriesPoint(BaseModel):
    date: date
    value: float


class SeriesResponse(BaseModel):
    tenant: TenantInfo
    period: PeriodInfo
    metric: str
    points: list[SeriesPoint]


# ─── Метаданные метрик ───────────────────────────────────────────────────

LABELS: dict[str, str] = {
    "active_chats": "Активные чаты",
    "new_chats": "Новые чаты",
    "bots_online": "Боты на связи",
    "chats_with_admin": "Чаты с правами бота",
    "coverage_ratio": "Покрытие модерацией",
    "violations_total": "Нарушения всего",
    "violations_profane": "Мат",
    "violations_phishing": "Фишинг",
    "violations_spam": "Спам-джойны",
    "sanctions_warn": "Предупреждения",
    "sanctions_mute": "Мьюты",
    "sanctions_kick": "Кики",
    "sanctions_ban": "Баны",
    "broadcasts_sent": "Рассылки отправлены",
    "deliveries_ok": "Доставлено",
    "deliveries_failed": "Ошибок доставки",
}

#: Потоковые метрики: за окно суммируются. Остальные — состояния («last»).
STREAM_METRICS: frozenset[str] = frozenset({
    "new_chats",
    "violations_total",
    "violations_profane",
    "violations_phishing",
    "violations_spam",
    "sanctions_warn",
    "sanctions_mute",
    "sanctions_kick",
    "sanctions_ban",
    "broadcasts_sent",
    "deliveries_ok",
    "deliveries_failed",
})

SERIES_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("coverage", (
        "active_chats",
        "new_chats",
        "bots_online",
        "chats_with_admin",
        "coverage_ratio",
    )),
    ("violations", (
        "violations_total",
        "violations_profane",
        "violations_phishing",
        "violations_spam",
    )),
    ("sanctions", (
        "sanctions_warn",
        "sanctions_mute",
        "sanctions_kick",
        "sanctions_ban",
    )),
    ("broadcasts", (
        "broadcasts_sent",
        "deliveries_ok",
        "deliveries_failed",
    )),
)


# ─── Хелперы ─────────────────────────────────────────────────────────────


async def _resolve_tenant(
    principal: Principal,
    tenant_id: uuid.UUID | None,
    session: Any,
) -> Tenant:
    """Тенант запроса. `?tenant_id=` разрешён только superadmin'у."""
    target = principal.tenant_id
    if tenant_id is not None and tenant_id != principal.tenant_id:
        if principal.role is not UserRole.superadmin:
            raise HTTPException(
                status_code=403,
                detail="Недостаточно прав для чтения статистики другого тенанта",
            )
        target = tenant_id
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == target))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant


async def _snapshot_rows(
    session: Any,
    tenant_id: uuid.UUID,
    start: date,
    end: date,
) -> dict[date, dict[str, float]]:
    """Снапшоты tenant-scope без разрезов: {дата: {метрика: значение}}."""
    result = await session.execute(
        select(StatsDaily.date, StatsDaily.metric, StatsDaily.value).where(
            StatsDaily.tenant_id == tenant_id,
            StatsDaily.scope == stats_agg.DEFAULT_SCOPE,
            StatsDaily.dims_hash == stats_agg.EMPTY_DIMS_HASH,
            StatsDaily.date >= start,
            StatsDaily.date <= end,
        )
    )
    out: dict[date, dict[str, float]] = {}
    for day, metric, value in result.all():
        out.setdefault(day, {})[metric] = float(value)
    return out


def _window(days: int, today: date) -> tuple[date, date]:
    end = today
    return end - timedelta(days=days - 1), end


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _aggregate(
    rows: dict[date, dict[str, float]],
    days: list[date],
    metric: str,
) -> float:
    if metric in STREAM_METRICS:
        return float(sum(rows.get(d, {}).get(metric, 0.0) for d in days))
    # Состояние: последнее по дате значение окна, пропуски игнорируем.
    for d in reversed(days):
        if metric in rows.get(d, {}):
            return float(rows[d][metric])
    return 0.0


def _tenant_info(tenant: Tenant) -> TenantInfo:
    return TenantInfo(id=tenant.id, slug=tenant.slug, name=tenant.name)


# ─── GET /stats/overview ─────────────────────────────────────────────────


@router.get("/overview", response_model=OverviewResponse)
async def get_overview(
    principal: ViewerDep,
    session: SessionDep,
    days: int = Query(30, ge=1, le=365),
    tenant_id: uuid.UUID | None = Query(None),
) -> OverviewResponse:
    tenant = await _resolve_tenant(principal, tenant_id, session)

    today = stats_agg.utc_today()
    start, end = _window(days, today)
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)

    current = await _snapshot_rows(session, tenant.id, start, end)
    previous = await _snapshot_rows(session, tenant.id, prev_start, prev_end)
    # Сегодняшний снапшот ещё не записан — досчитываем на лету (без записи).
    current[today] = await stats_agg.collect_metrics(session, tenant.id, today)

    days_cur = _days(start, end)
    days_prev = _days(prev_start, prev_end)

    cards: list[CardValue] = []
    for metric in stats_agg.M1_METRICS:
        value = _aggregate(current, days_cur, metric)
        prev_value = _aggregate(previous, days_prev, metric)
        delta = value - prev_value
        delta_pct = None if prev_value == 0 else round(delta / prev_value * 100, 2)
        cards.append(CardValue(
            metric=metric,
            label=LABELS.get(metric, metric),
            aggregation="sum" if metric in STREAM_METRICS else "last",
            value=round(value, 4),
            prev=round(prev_value, 4),
            delta=round(delta, 4),
            delta_pct=delta_pct,
        ))

    series = [
        OverviewSeries(
            key=key,
            metrics=list(metrics),
            points=[
                OverviewSeriesPoint(
                    date=d,
                    values={m: round(float(current.get(d, {}).get(m, 0.0)), 4) for m in metrics},
                )
                for d in days_cur
            ],
        )
        for key, metrics in SERIES_GROUPS
    ]

    return OverviewResponse(
        tenant=_tenant_info(tenant),
        period=PeriodInfo(days=days, date_from=start, date_to=end),
        cards=cards,
        series=series,
    )


# ─── GET /stats/series ───────────────────────────────────────────────────


@router.get("/series", response_model=SeriesResponse)
async def get_series(
    principal: ViewerDep,
    session: SessionDep,
    metric: str = Query(..., min_length=1),
    days: int = Query(30, ge=1, le=365),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    tenant_id: uuid.UUID | None = Query(None),
) -> SeriesResponse:
    if metric not in stats_agg.M1_METRICS:
        raise HTTPException(
            status_code=422,
            detail=f"Неизвестная метрика: {metric}",
        )
    if (date_from is None) != (date_to is None):
        raise HTTPException(
            status_code=422,
            detail="date_from и date_to задаются вместе",
        )

    tenant = await _resolve_tenant(principal, tenant_id, session)
    today = stats_agg.utc_today()

    if date_from is not None and date_to is not None:
        if date_from > date_to:
            raise HTTPException(
                status_code=422, detail="date_from больше date_to"
            )
        start, end = date_from, date_to
    else:
        start, end = _window(days, today)

    rows = await _snapshot_rows(session, tenant.id, start, end)
    if start <= today <= end:
        # Сегодняшний день — на лету, как в /overview.
        rows[today] = await stats_agg.collect_metrics(session, tenant.id, today)

    window_days = _days(start, end)
    points = [
        SeriesPoint(date=d, value=round(float(rows.get(d, {}).get(metric, 0.0)), 4))
        for d in window_days
    ]

    return SeriesResponse(
        tenant=_tenant_info(tenant),
        period=PeriodInfo(days=len(window_days), date_from=start, date_to=end),
        metric=metric,
        points=points,
    )
