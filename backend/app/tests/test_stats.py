"""Тесты аналитики M1: `stats_daily`, агрегация, GET /stats/*.

Без реальной БД: сессии — фейки (как в test_retention.py/test_job_lock.py),
SQL проверяем компиляцией в postgresql-диалект.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from sqlalchemy.dialects import postgresql  # noqa: E402

from app.services import stats_agg  # noqa: E402

TENANT_ID = uuid.uuid4()
OTHER_TENANT_ID = uuid.uuid4()
TODAY = date(2026, 12, 8)


def _run(coro):
    return asyncio.run(coro)


def _sql(stmt, *, literal: bool = True) -> str:
    kwargs = {"literal_binds": True} if literal else {}
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs=kwargs))


# ── Фейковые результаты/сессии ───────────────────────────────────────────


class _Result:
    def __init__(self, *, value=None, rows=None, one=None):
        self._value = value
        self._rows = rows or []
        self._one = one

    def scalar(self):
        return self._value

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._one

    def scalars(self):
        return _Result(rows=self._rows)


class _Txn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _CountSession:
    """Очередь скалярных ответов на count-запросы collect_metrics."""

    def __init__(self, values: list[float]):
        self.values = list(values)
        self.stmts: list = []
        self.begins = 0

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return _Result(value=self.values.pop(0) if self.values else 0)

    def begin(self):
        self.begins += 1
        return _Txn()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _Factory:
    def __init__(self, sessions):
        self._sessions = list(sessions)

    def __call__(self):
        return self._sessions.pop(0)


class _TenantListSession:
    def __init__(self, ids):
        self.ids = ids

    async def execute(self, stmt):
        return _Result(rows=self.ids)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


# ── dims_hash ────────────────────────────────────────────────────────────


def test_dims_hash_is_order_insensitive():
    assert stats_agg.dims_hash({"chat": 1, "uk": 2}) == stats_agg.dims_hash(
        {"uk": 2, "chat": 1}
    )


def test_dims_hash_differs_for_different_dims():
    assert stats_agg.dims_hash({"chat": 1}) != stats_agg.dims_hash({"chat": 2})
    assert stats_agg.dims_hash({}) != stats_agg.dims_hash({"chat": 1})


def test_empty_dims_hash_constant_matches():
    assert stats_agg.EMPTY_DIMS_HASH == stats_agg.dims_hash({})
    assert len(stats_agg.EMPTY_DIMS_HASH) == 32


# ── build_upsert ─────────────────────────────────────────────────────────


def test_build_upsert_is_idempotent_insert():
    metrics = {m: 1.0 for m in stats_agg.M1_METRICS}
    stmt = stats_agg.build_upsert(TENANT_ID, TODAY, metrics)
    sql = _sql(stmt, literal=False)

    assert "INSERT INTO stats_daily" in sql
    assert "ON CONFLICT ON CONSTRAINT uq_stats_daily DO UPDATE" in sql
    assert "value = excluded.value" in sql
    # 16 метрик × 8 колонок (id, tenant_id, date, scope, dims, dims_hash, metric, value)
    assert len(stmt.compile(dialect=postgresql.dialect()).params) == 16 * 8


def test_build_upsert_has_all_m1_metrics():
    metrics = {m: 1.0 for m in stats_agg.M1_METRICS}
    stmt = stats_agg.build_upsert(TENANT_ID, TODAY, metrics)
    # Имена метрик уходят bind-параметрами (metric_m0 … metric_m15), не литералами.
    params = stmt.compile(dialect=postgresql.dialect()).params
    assert {params[k] for k in params if k.startswith("metric_m")} == set(
        stats_agg.M1_METRICS
    )
    assert len(stats_agg.M1_METRICS) == 16


# ── collect_metrics ──────────────────────────────────────────────────────


COLLECT_VALUES = [10, 3, 2, 5, 4, 7, 4, 2, 1, 3, 1, 1, 1, 6, 20, 2]


def test_collect_metrics_values_and_coverage():
    session = _CountSession(COLLECT_VALUES)
    out = _run(stats_agg.collect_metrics(session, TENANT_ID, date(2026, 12, 7)))

    assert out["active_chats"] == 10.0
    assert out["new_chats"] == 3.0
    assert out["bots_online"] == 2.0
    assert out["chats_with_admin"] == 4.0
    assert out["coverage_ratio"] == pytest.approx(4 / 5)
    assert out["violations_total"] == 7.0
    assert out["violations_spam"] == 1.0
    assert out["sanctions_mute"] == 1.0
    assert out["broadcasts_sent"] == 6.0
    assert out["deliveries_ok"] == 20.0
    assert out["deliveries_failed"] == 2.0
    assert set(out) == set(stats_agg.M1_METRICS)
    assert len(session.stmts) == 16


def test_collect_metrics_has_no_zero_division_without_group_chats():
    values = list(COLLECT_VALUES)
    values[3] = 0  # group_chats
    values[4] = 0  # chats_with_admin
    out = _run(
        stats_agg.collect_metrics(
            _CountSession(values), TENANT_ID, date(2026, 12, 7)
        )
    )
    assert out["coverage_ratio"] == 0.0


def test_collect_metrics_sql_sources():
    session = _CountSession(COLLECT_VALUES)
    _run(stats_agg.collect_metrics(session, TENANT_ID, date(2026, 12, 7)))
    sqls = [_sql(s) for s in session.stmts]

    # active_chats / new_chats — по chats; день — UTC [00:00, 24:00).
    assert "FROM chats" in sqls[0] and "chats.status = 'active'" in sqls[0]
    assert "chats.created_at >= '2026-12-07 00:00:00+00:00'" in sqls[1]
    assert "chats.created_at < '2026-12-08 00:00:00+00:00'" in sqls[1]
    # боты — только активные.
    assert "FROM bots" in sqls[2] and "bots.status = 'active'" in sqls[2]
    # нарушения — profanity/phishing, спам — join_spam_incident.
    assert "violation.kind = 'profanity'" in sqls[6]
    assert "violation.kind = 'phishing'" in sqls[7]
    assert "FROM join_spam_incident" in sqls[8]
    # санкции — по action_taken.
    assert "violation.action_taken = 'warn'" in sqls[9]
    assert "violation.action_taken LIKE 'mute%%'" in sqls[10]
    assert "violation.action_taken = 'kick'" in sqls[11]
    assert "violation.action_taken = 'ban'" in sqls[12]
    # рассылки — только родительские.
    assert "broadcast.parent_id IS NULL" in sqls[13]
    assert "broadcast_delivery.status IN ('sent', 'edited')" in sqls[14]
    assert "broadcast_delivery.error IS NULL" in sqls[14]
    assert "broadcast_delivery.status = 'failed'" in sqls[15]


# ── compute_daily ────────────────────────────────────────────────────────


def test_compute_daily_collects_and_upserts():
    session = _CountSession(COLLECT_VALUES + [0])  # +1 ответ на upsert
    out = _run(
        stats_agg.compute_daily(TENANT_ID, TODAY, session_factory=_Factory([session]))
    )

    assert session.begins == 1
    assert len(session.stmts) == 17
    assert isinstance(out, dict) and len(out) == 16
    assert "INSERT INTO stats_daily" in _sql(session.stmts[-1], literal=False)


# ── compute_all_tenants / run_backfill ───────────────────────────────────


def test_compute_all_tenants_survives_single_failure(monkeypatch):
    ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    factory = _Factory([_TenantListSession(ids)])
    calls: list[uuid.UUID] = []

    async def fake_daily(tenant_id, day, *, session_factory=None):
        calls.append(tenant_id)
        if tenant_id == ids[1]:
            raise RuntimeError("boom")
        return {}

    monkeypatch.setattr(stats_agg, "compute_daily", fake_daily)

    out = _run(stats_agg.compute_all_tenants(TODAY, session_factory=factory))

    assert calls == ids
    assert out == {"tenants_ok": 2, "tenants_failed": 1}


def test_run_backfill_skips_existing_except_yesterday(monkeypatch):
    checked: list[date] = []
    computed: list[date] = []

    async def fake_has(day, factory):
        checked.append(day)
        return day == date(2026, 12, 5)

    async def fake_all(day, *, session_factory=None):
        computed.append(day)
        return {"tenants_ok": 3, "tenants_failed": 0}

    monkeypatch.setattr(stats_agg, "_has_snapshot", fake_has)
    monkeypatch.setattr(stats_agg, "compute_all_tenants", fake_all)

    out = _run(stats_agg.run_backfill(3, today=TODAY))

    # Вчера (12-07) пересчитываем всегда; 12-06 нет снапшота; 12-05 есть.
    assert computed == [date(2026, 12, 7), date(2026, 12, 6)]
    assert checked == [date(2026, 12, 6), date(2026, 12, 5)]
    assert out == {
        "days_requested": 3,
        "days_skipped": 1,
        "snapshots_written": 6,
        "tenants_failed": 0,
    }


def test_run_forever_exits_when_disabled(monkeypatch):
    monkeypatch.setattr(stats_agg.settings, "stats_enabled", False)
    # Не должно зависнуть в бесконечном цикле.
    _run(asyncio.wait_for(stats_agg.run_forever(), timeout=2))


# ── API /stats/* ─────────────────────────────────────────────────────────


class _ApiResult(_Result):
    pass


class _ApiSession:
    def __init__(self, results: list[_ApiResult]):
        self._results = list(results)
        self.stmts: list = []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return self._results.pop(0)


@pytest.fixture
def stats_api(monkeypatch):
    """TestClient + переопределение auth/session, без реальной БД."""
    from fastapi.testclient import TestClient

    from app.api.v1.deps import Principal, get_principal, get_redis, get_session
    from app.db.models.core import UserRole
    from app.main import app

    monkeypatch.setattr(stats_agg, "utc_today", lambda now=None: TODAY)

    state: dict = {"session": None, "principal": None}

    async def _session():
        return state["session"]

    async def _redis():
        return None

    async def _principal():
        return state["principal"]

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_redis] = _redis
    app.dependency_overrides[get_principal] = _principal
    client = TestClient(app)

    def set_principal(role: UserRole, tenant_id: uuid.UUID = TENANT_ID):
        state["principal"] = Principal(
            user_id=uuid.uuid4(), tenant_id=tenant_id, role=role
        )

    def set_session(results: list[_ApiResult]):
        state["session"] = _ApiSession(results)

    try:
        yield SimpleNamespace(
            client=client,
            set_principal=set_principal,
            set_session=set_session,
            state=state,
            app=app,
            monkeypatch=monkeypatch,
        )
    finally:
        for dep in (get_session, get_redis, get_principal):
            app.dependency_overrides.pop(dep, None)


def _tenant_row(tenant_id=TENANT_ID, slug="demo", name="Демо"):
    return SimpleNamespace(id=tenant_id, slug=slug, name=name)


def test_overview_requires_auth(stats_api):
    # get_principal не переопределён, X-Admin-Token/Bearer не переданы.
    del stats_api.app.dependency_overrides[
        __import__("app.api.v1.deps", fromlist=["get_principal"]).get_principal
    ]
    stats_api.state["session"] = _ApiSession([])

    response = stats_api.client.get("/api/v1/stats/overview")

    assert response.status_code == 401


def test_overview_for_viewer(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.viewer)
    stats_api.set_session([
        _ApiResult(one=_tenant_row()),
        # текущее окно days=2: 12-07
        _ApiResult(rows=[(date(2026, 12, 7), "new_chats", 3),
                         (date(2026, 12, 7), "active_chats", 9)]),
        # предыдущее окно: 12-05, 12-06
        _ApiResult(rows=[(date(2026, 12, 5), "new_chats", 2),
                         (date(2026, 12, 6), "new_chats", 2),
                         (date(2026, 12, 6), "active_chats", 8)]),
    ])

    async def fake_collect(session, tenant_id, day):
        return {"new_chats": 1.0, "active_chats": 10.0}

    stats_api.monkeypatch.setattr(stats_agg, "collect_metrics", fake_collect)

    response = stats_api.client.get("/api/v1/stats/overview?days=2")

    assert response.status_code == 200
    body = response.json()
    assert body["tenant"] == {
        "id": str(TENANT_ID), "slug": "demo", "name": "Демо"
    }
    assert body["period"] == {
        "days": 2,
        "date_from": "2026-12-07",
        "date_to": "2026-12-08",
        "timezone": "UTC",
    }
    cards = {c["metric"]: c for c in body["cards"]}
    assert len(cards) == 16
    # new_chats — поток: 3 (12-07) + 1 (сегодня) = 4; prev 2+2 = 4.
    assert cards["new_chats"]["aggregation"] == "sum"
    assert cards["new_chats"]["value"] == 4.0
    assert cards["new_chats"]["prev"] == 4.0
    assert cards["new_chats"]["delta"] == 0.0
    assert cards["new_chats"]["delta_pct"] == 0.0
    # active_chats — состояние: последнее значение (сегодня) = 10; prev = 8.
    assert cards["active_chats"]["aggregation"] == "last"
    assert cards["active_chats"]["value"] == 10.0
    assert cards["active_chats"]["prev"] == 8.0
    assert cards["active_chats"]["delta_pct"] == 25.0
    # Метрики без данных — нули, delta_pct = None.
    assert cards["violations_total"]["value"] == 0.0
    assert cards["violations_total"]["delta_pct"] is None
    # Ряды: 4 группы, точки по всем дням окна.
    series = {s["key"]: s for s in body["series"]}
    assert set(series) == {"coverage", "violations", "sanctions", "broadcasts"}
    assert [p["date"] for p in series["coverage"]["points"]] == [
        "2026-12-07", "2026-12-08"
    ]
    assert series["coverage"]["points"][0]["values"]["new_chats"] == 3.0
    assert series["coverage"]["points"][1]["values"]["active_chats"] == 10.0
    assert series["violations"]["points"][0]["values"]["violations_total"] == 0.0


def test_overview_foreign_tenant_forbidden(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.tenant_admin)
    stats_api.set_session([])

    response = stats_api.client.get(
        f"/api/v1/stats/overview?tenant_id={OTHER_TENANT_ID}"
    )

    assert response.status_code == 403


def test_overview_superadmin_can_select_tenant(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.superadmin)
    stats_api.set_session([
        _ApiResult(one=_tenant_row(OTHER_TENANT_ID, "other", "Другой")),
        _ApiResult(rows=[]),
        _ApiResult(rows=[]),
    ])

    async def fake_collect(session, tenant_id, day):
        return {}

    stats_api.monkeypatch.setattr(stats_agg, "collect_metrics", fake_collect)

    response = stats_api.client.get(
        f"/api/v1/stats/overview?days=1&tenant_id={OTHER_TENANT_ID}"
    )

    assert response.status_code == 200
    assert response.json()["tenant"]["id"] == str(OTHER_TENANT_ID)


def test_overview_unknown_tenant_404(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.superadmin)
    stats_api.set_session([_ApiResult(one=None)])

    response = stats_api.client.get(
        f"/api/v1/stats/overview?tenant_id={OTHER_TENANT_ID}"
    )

    assert response.status_code == 404


def test_series_requires_metric(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.viewer)
    stats_api.set_session([])

    response = stats_api.client.get("/api/v1/stats/series")

    assert response.status_code == 422


def test_series_rejects_unknown_metric(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.viewer)
    stats_api.set_session([])

    response = stats_api.client.get("/api/v1/stats/series?metric=bogus")

    assert response.status_code == 422


def test_series_dense_zero_filled(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.viewer)
    stats_api.set_session([
        _ApiResult(one=_tenant_row()),
        _ApiResult(rows=[(date(2026, 12, 7), "new_chats", 4)]),
    ])

    async def fake_collect(session, tenant_id, day):
        return {"new_chats": 5.0}

    stats_api.monkeypatch.setattr(stats_agg, "collect_metrics", fake_collect)

    response = stats_api.client.get(
        "/api/v1/stats/series?metric=new_chats&days=2"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["metric"] == "new_chats"
    assert body["period"]["days"] == 2
    assert body["points"] == [
        {"date": "2026-12-07", "value": 4.0},
        {"date": "2026-12-08", "value": 5.0},
    ]


def test_series_explicit_dates_skip_live_today(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.viewer)
    stats_api.set_session([
        _ApiResult(one=_tenant_row()),
        _ApiResult(rows=[(date(2026, 11, 2), "new_chats", 7)]),
    ])

    async def must_not_call(session, tenant_id, day):  # pragma: no cover
        raise AssertionError("collect_metrics не должен вызываться для прошлого окна")

    stats_api.monkeypatch.setattr(stats_agg, "collect_metrics", must_not_call)

    response = stats_api.client.get(
        "/api/v1/stats/series?metric=new_chats"
        "&date_from=2026-11-01&date_to=2026-11-03"
    )

    assert response.status_code == 200
    assert response.json()["points"] == [
        {"date": "2026-11-01", "value": 0.0},
        {"date": "2026-11-02", "value": 7.0},
        {"date": "2026-11-03", "value": 0.0},
    ]


def test_series_partial_dates_rejected(stats_api):
    from app.db.models.core import UserRole

    stats_api.set_principal(UserRole.viewer)
    stats_api.set_session([])

    response = stats_api.client.get(
        "/api/v1/stats/series?metric=new_chats&date_from=2026-11-01"
    )

    assert response.status_code == 422


def test_resolve_tenant_rejects_foreign_for_non_superadmin():
    from app.api.v1 import stats as stats_api_mod
    from app.api.v1.deps import Principal
    from app.db.models.core import UserRole

    principal = Principal(
        user_id=uuid.uuid4(), tenant_id=TENANT_ID, role=UserRole.operator
    )

    with pytest.raises(HTTPException) as exc:
        _run(stats_api_mod._resolve_tenant(principal, OTHER_TENANT_ID, _ApiSession([])))

    assert exc.value.status_code == 403


def test_snapshot_rows_filters_by_tenant_and_empty_dims():
    from app.api.v1 import stats as stats_api_mod

    session = _ApiSession([
        _ApiResult(rows=[
            (date(2026, 12, 7), "new_chats", 3),
            (date(2026, 12, 7), "active_chats", 9),
        ])
    ])

    out = _run(stats_api_mod._snapshot_rows(
        session, TENANT_ID, date(2026, 12, 7), date(2026, 12, 8)
    ))

    assert out == {
        date(2026, 12, 7): {"new_chats": 3.0, "active_chats": 9.0}
    }
    sql = _sql(session.stmts[0])
    assert f"stats_daily.tenant_id = '{TENANT_ID}'" in sql
    assert "stats_daily.scope = 'tenant'" in sql
    assert f"stats_daily.dims_hash = '{stats_agg.EMPTY_DIMS_HASH}'" in sql
    assert "stats_daily.date >= '2026-12-07'" in sql
    assert "stats_daily.date <= '2026-12-08'" in sql
