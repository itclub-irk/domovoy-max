"""Тесты антискам-детектора массовых добавлений (трек «Служба ЖКХ ИО»).

Без реальной БД/Redis: AsyncSessionLocal патчится фейковой сессией, Redis —
in-memory stub (zset окна + kv для кэша списков). Асинхронные кейсы — через
asyncio.run (pytest-asyncio в проекте нет), sqlalchemy/asyncpg пропускаем
через importorskip.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.api.v1 import region as region_api  # noqa: E402
from app.db.models.core import AuditLog  # noqa: E402
from app.db.models.region import JoinBlacklist, JoinSpamIncident, RegionalWhitelist  # noqa: E402
from app.services import joinspam  # noqa: E402


# ── Фейки ────────────────────────────────────────────────────────────────


class _FakeScalars:
    def __init__(self, value):
        self._value = value

    def all(self):
        if isinstance(self._value, (list, tuple, set)):
            return list(self._value)
        return []


class _FakeResult:
    """Результат одного execute: скаляры отдаются по очереди из очереди сессии."""

    def __init__(self, scalars: list):
        self._scalars = list(scalars)

    def _next(self):
        return self._scalars.pop(0) if self._scalars else None

    def scalar_one_or_none(self):
        return self._next()

    def scalars(self):
        return _FakeScalars(self._next())


class _FakeSession:
    """Минимальный AsyncSession: execute отдаёт скаляры по очереди,
    add/delete/commit — заглушки; commit_error — одноразовый сбой commit
    (для теста гонки вставки)."""

    def __init__(self, scalars: list, commit_error: Exception | None = None):
        self._result = _FakeResult(scalars)
        self.added: list = []
        self.deleted: list = []
        self.commit_error = commit_error
        self.rollbacks = 0

    async def execute(self, stmt):
        return self._result

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        if self.commit_error is not None:
            error, self.commit_error = self.commit_error, None
            raise error

    async def rollback(self):
        self.rollbacks += 1

    async def flush(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _SessionFactory:
    """Очередь фейковых сессий: каждый `async with AsyncSessionLocal()`
    получает свою. Элемент очереди — список скаляров или готовый _FakeSession."""

    def __init__(self, scalars_queue: list):
        self._queue = list(scalars_queue)
        self.sessions: list[_FakeSession] = []

    def __call__(self):
        entry = self._queue.pop(0) if self._queue else []
        session = entry if isinstance(entry, _FakeSession) else _FakeSession(entry)
        self.sessions.append(session)
        return session


class _FakeRedis:
    """In-memory stub Redis: sorted-set окна (store) + kv для кэша списков.

    down=True — все команды падают ConnectionError (имитация недоступного
    Redis при живом клиенте)."""

    def __init__(self, down: bool = False):
        self.store: dict[str, dict[str, int]] = {}
        self.kv: dict[str, str] = {}
        self.down = down
        self.set_calls: list[tuple] = []

    def _check(self):
        if self.down:
            raise ConnectionError("redis is down")

    async def get(self, key):
        self._check()
        return self.kv.get(key)

    async def set(self, key, value, ex=None):
        self._check()
        self.kv[key] = value
        self.set_calls.append((key, value, ex))
        return True

    async def delete(self, key):
        self._check()
        self.kv.pop(key, None)
        return 1

    async def incr(self, key):
        self._check()
        self.kv[key] = str(int(self.kv.get(key, 0)) + 1)
        return int(self.kv[key])

    async def zadd(self, key, mapping):
        self._check()
        self.store.setdefault(key, {}).update(mapping)

    async def zremrangebyscore(self, key, min_s, max_s):
        self._check()
        self.store[key] = {
            m: s for m, s in self.store.get(key, {}).items()
            if not (min_s <= s <= max_s)
        }

    async def expire(self, key, ttl):
        self._check()

    async def zcard(self, key):
        self._check()
        return len(self.store.get(key, {}))

    async def zrange(self, key, start, stop):
        self._check()
        return sorted(self.store.get(key, {}).keys(),
                      key=lambda c: self.store[key][c])


def _seed_cache(redis: _FakeRedis, tenant_id, kind: str, ids: list[int]) -> None:
    redis.kv[joinspam.trust_cache_key(kind, tenant_id)] = json.dumps(ids)


def _tenant_id() -> uuid.UUID:
    return uuid.uuid4()


def _call(redis, tenant_id, user_id, chat_id, settings=None, inviter_id=None):
    return joinspam.handle_user_added(
        redis,
        tenant_id=tenant_id,
        tenant_settings=settings or {},
        external_chat_id=chat_id,
        chat_title=f"Чат {chat_id}",
        user_id=user_id,
        user_name="Скамер",
        inviter_id=inviter_id,
    )


# ── Регистрация маршрутов ────────────────────────────────────────────────


def test_region_routes_registered() -> None:
    # FastAPI регистрирует GET и POST одного пути отдельными маршрутами —
    # собираем методы по пути в множество.
    paths: dict[str, set[str]] = {}
    for r in region_api.router.routes:
        paths.setdefault(r.path, set()).update(r.methods)
    assert paths.get("/region/geo-facets") == {"GET"}
    assert paths.get("/region/chats/{chat_id}/geo") == {"PUT"}
    assert paths.get("/region/registry/import") == {"POST"}
    assert paths.get("/region/whitelist") == {"GET", "POST"}
    assert paths.get("/region/whitelist/{entry_id}") == {"DELETE"}
    assert paths.get("/region/blacklist") == {"GET", "POST"}
    assert paths.get("/region/blacklist/{entry_id}") == {"DELETE"}
    assert paths.get("/region/joinspam/incidents") == {"GET"}
    assert paths.get("/region/joinspam/incidents/{incident_id}/resolve") == {"POST"}
    assert paths.get("/region/joinspam/incidents/{incident_id}/kick") == {"POST"}
    assert paths.get("/region/members/remove") == {"POST"}
    assert paths.get("/region/members/remove/preview") == {"POST"}
    assert paths.get("/region/members/remove/{job_id}") == {"GET"}


def test_segment_preview_route_registered() -> None:
    from app.api.v1 import broadcasts as bc_api
    routes = {(r.path, tuple(sorted(r.methods))) for r in bc_api.router.routes}
    assert ("/broadcasts/segment/preview", ("POST",)) in routes
    assert ("/broadcasts/{broadcast_id}/edit", ("POST",)) in routes
    assert ("/broadcasts/{broadcast_id}/revoke", ("POST",)) in routes


# ── Пороги из настроек ────────────────────────────────────────────────────


def test_settings_defaults() -> None:
    threshold, window, auto_kick = joinspam.get_joinspam_settings({})
    assert threshold == joinspam.DEFAULT_CHATS_THRESHOLD
    assert window == joinspam.DEFAULT_WINDOW_MINUTES
    assert auto_kick is False


def test_settings_custom_and_broken() -> None:
    threshold, window, auto_kick = joinspam.get_joinspam_settings({
        "joinspam_chats_threshold": 3,
        "joinspam_window_minutes": 2,
        "joinspam_auto_kick": True,
    })
    assert (threshold, window, auto_kick) == (3, 2, True)
    threshold, window, _ = joinspam.get_joinspam_settings({
        "joinspam_chats_threshold": "не число",
    })
    assert threshold == joinspam.DEFAULT_CHATS_THRESHOLD


# ── Детектор ──────────────────────────────────────────────────────────────


def test_below_threshold_no_incident(monkeypatch) -> None:
    # Сессия 1: whitelist=None, blacklist=None → поток идёт в Redis-окно
    factory = _SessionFactory([[None, None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()

    out = asyncio.run(_call(redis, tenant, 42, -1001,
                            settings={"joinspam_chats_threshold": 3}))
    assert out["outcome"] == "below_threshold"
    assert out["count"] == 1


def test_whitelisted_user_skips_detector(monkeypatch) -> None:
    # Сессия 1: whitelist содержит 42, blacklist пуст → детектор молчит,
    # окно в Redis не трогаем
    factory = _SessionFactory([[[42]]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()

    out = asyncio.run(_call(redis, tenant, 42, -1001))
    assert out["outcome"] == "whitelisted"
    assert redis.store == {}  # окно не начинали


def test_threshold_creates_incident(monkeypatch) -> None:
    # Сессия 1 (вызов 1): wl/bl пусты и прогреты в кэш; вызовы 2-3 списки
    # берут из кэша; сессия 2: open-инцидента нет → создаём
    factory = _SessionFactory([[None, None], [None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()
    settings = {"joinspam_chats_threshold": 3, "joinspam_window_minutes": 10}

    assert asyncio.run(_call(redis, tenant, 42, -1001, settings))["outcome"] == "below_threshold"
    assert asyncio.run(_call(redis, tenant, 42, -1002, settings))["outcome"] == "below_threshold"
    out = asyncio.run(_call(redis, tenant, 42, -1003, settings))

    assert out["outcome"] == "incident_created"
    # В последней сессии: записан JoinSpamIncident + audit joinspam.incident_create
    last = factory.sessions[-1]
    assert any(isinstance(o, JoinSpamIncident) for o in last.added)
    assert any(isinstance(o, AuditLog) and o.action == "joinspam.incident_create"
               for o in last.added)


def test_open_incident_dedupes(monkeypatch) -> None:
    # Сессия 1 (вызов 1): списки пусты; сессия 2: открытый инцидент уже есть → update
    existing = JoinSpamIncident(
        tenant_id=_tenant_id(), external_user_id=42, user_name="Скамер",
        chat_ids=[], chats_count=0, window_minutes=10, status="open",
    )
    factory = _SessionFactory([[None, None], [existing]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()
    settings = {"joinspam_chats_threshold": 3, "joinspam_window_minutes": 10}

    asyncio.run(_call(redis, tenant, 42, -1001, settings))
    asyncio.run(_call(redis, tenant, 42, -1002, settings))
    out = asyncio.run(_call(redis, tenant, 42, -1003, settings))

    assert out["outcome"] == "incident_updated"
    assert existing.chats_count == 3  # снимок обновлён, новый инцидент не создан


def test_blacklisted_user_alerts(monkeypatch) -> None:
    # Сессия списков: wl пуст, bl содержит 42 → audit blacklist_join,
    # инцидент не создаём; audit пишется в отдельной сессии
    factory = _SessionFactory([[None, [42]]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()

    out = asyncio.run(_call(redis, tenant, 42, -1001))
    assert out["outcome"] == "blacklisted"
    assert out["auto_kicked"] is False
    assert any(isinstance(o, AuditLog) and o.action == "joinspam.blacklist_join"
               for o in factory.sessions[-1].added)


def test_no_redis_skips(monkeypatch) -> None:
    # Без Redis детектор молчит, но списки проверяются из БД, а потеря окна
    # пишется error-событием со счётчиком — молчаливой деградации нет
    factory = _SessionFactory([[None, None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    with capture_logs() as logs:
        out = asyncio.run(_call(None, _tenant_id(), 42, -1001))
    assert out["outcome"] == "skipped_no_redis"
    assert factory.sessions  # списки читались из БД
    failed = [e for e in logs if e["event"] == "user_added.joinspam_failed"]
    assert failed and failed[-1]["reason"] == "redis_unavailable"
    assert failed[-1]["failure_count"] >= 1


# ── Inviter-трекинг (кто добавлял — скамер добавляет жертв/ботов) ────────────


def test_inviter_window_creates_incident(monkeypatch) -> None:
    # Один и тот же приглашающий (99) добавляет РАЗНЫХ пользователей в чаты:
    # счётчик идёт по приглашающему, инцидент — subject_kind='inviter'.
    # Порог 2: вызов 1 — пользователь 42+inviter 99; вызов 2 — пользователь 43+inviter 99.
    # Сессия 1 (вызов 1): списки пусты и прогреты в кэш; вызов 2 — из кэша;
    # сессия 2: open-инцидента по приглашающему нет → создаём.
    factory = _SessionFactory([[None, None], [None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()
    settings = {"joinspam_chats_threshold": 2, "joinspam_window_minutes": 10}

    out1 = asyncio.run(_call(redis, tenant, 42, -1001, settings, inviter_id=99))
    assert out1["outcome"] == "below_threshold"
    assert out1["inviter"]["outcome"] == "below_threshold"

    out2 = asyncio.run(_call(redis, tenant, 43, -1002, settings, inviter_id=99))
    assert out2["outcome"] == "below_threshold"
    assert out2["inviter"]["outcome"] == "incident_created"
    inc = next(o for o in factory.sessions[-1].added if isinstance(o, JoinSpamIncident))
    assert inc.subject_kind == "inviter"
    assert inc.external_user_id == 99


def test_inviter_same_as_user_not_tracked_twice(monkeypatch) -> None:
    # inviter_id == user_id (сам себя добавил?) — дублирующего трека нет
    factory = _SessionFactory([[None, None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    out = asyncio.run(_call(redis, _tenant_id(), 42, -1001, inviter_id=42))
    assert out["outcome"] == "below_threshold"
    assert "inviter" not in out


def test_invite_link_has_no_inviter_track(monkeypatch) -> None:
    # Вступление по invite-link (inviter_id=None) — трекается только пользователь
    factory = _SessionFactory([[None, None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    out = asyncio.run(_call(redis, _tenant_id(), 42, -1001, inviter_id=None))
    assert out["outcome"] == "below_threshold"
    assert "inviter" not in out


def test_inviter_whitelisted(monkeypatch) -> None:
    # Приглашающий в whitelist (например, сотрудник УК) — его трек молчит,
    # пользователь трекается обычным образом. Кэш уже прогрет обоими списками.
    redis = _FakeRedis()
    tenant = _tenant_id()
    _seed_cache(redis, tenant, "wl", [99])
    _seed_cache(redis, tenant, "bl", [])
    factory = _SessionFactory([])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    out = asyncio.run(_call(redis, tenant, 42, -1001, inviter_id=99))
    assert out["outcome"] == "below_threshold"
    assert out["inviter"]["outcome"] == "whitelisted"
    assert factory.sessions == []  # оба списка из кэша


# ── Resolve ───────────────────────────────────────────────────────────────


def test_resolve_blacklisted_creates_blacklist(monkeypatch) -> None:
    tenant = _tenant_id()
    incident = JoinSpamIncident(
        tenant_id=tenant, external_user_id=42, user_name="Скамер",
        chat_ids=[], chats_count=5, window_minutes=10, status="open",
    )
    # Сессия: incident найден, blacklist дубля нет
    factory = _SessionFactory([[incident, None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    out = asyncio.run(joinspam.resolve_incident(
        incident_id=uuid.uuid4(), tenant_id=tenant,
        actor_user_id=None, action="blacklisted", note="скам",
    ))
    assert out is incident
    assert incident.status == "resolved"
    assert incident.action_taken == "blacklisted"
    assert any(isinstance(o, JoinBlacklist) for o in factory.sessions[0].added)
    assert any(isinstance(o, AuditLog) and o.action == "joinspam.incident_blacklisted"
               for o in factory.sessions[0].added)


def test_resolve_dismissed(monkeypatch) -> None:
    tenant = _tenant_id()
    incident = JoinSpamIncident(
        tenant_id=tenant, external_user_id=42, user_name="Безопасник",
        chat_ids=[], chats_count=5, window_minutes=10, status="open",
    )
    factory = _SessionFactory([[incident]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    out = asyncio.run(joinspam.resolve_incident(
        incident_id=uuid.uuid4(), tenant_id=tenant,
        actor_user_id=None, action="dismissed",
    ))
    assert out.status == "dismissed"
    assert out.action_taken == "dismissed"


# ── Кэш списков whitelist/blacklist ──────────────────────────────────────


def test_trust_cache_hit_skips_db(monkeypatch) -> None:
    # Оба списка в кэше → БД не трогаем вовсе
    redis = _FakeRedis()
    tenant = _tenant_id()
    _seed_cache(redis, tenant, "wl", [42])
    _seed_cache(redis, tenant, "bl", [])
    factory = _SessionFactory([])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    out = asyncio.run(_call(redis, tenant, 42, -1001))
    assert out["outcome"] == "whitelisted"
    assert factory.sessions == []


def test_trust_cache_miss_reads_db_and_warms(monkeypatch) -> None:
    # Промах кэша: один заход в БД на оба списка + прогрев с TTL 60с
    redis = _FakeRedis()
    tenant = _tenant_id()
    factory = _SessionFactory([[[42]]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    out = asyncio.run(_call(redis, tenant, 42, -1001))
    assert out["outcome"] == "whitelisted"
    assert len(factory.sessions) == 1
    assert json.loads(redis.kv[joinspam.trust_cache_key("wl", tenant)]) == [42]
    assert json.loads(redis.kv[joinspam.trust_cache_key("bl", tenant)]) == []
    assert all(ex == joinspam.TRUST_LIST_TTL_SECONDS for _, _, ex in redis.set_calls)

    # Повторное событие — из кэша, новых сессий БД нет
    out2 = asyncio.run(_call(redis, tenant, 77, -1002))
    assert out2["outcome"] == "below_threshold"
    assert len(factory.sessions) == 1


def test_trust_cache_invalidation() -> None:
    redis = _FakeRedis()
    tenant = _tenant_id()
    _seed_cache(redis, tenant, "wl", [1])
    _seed_cache(redis, tenant, "bl", [2])

    asyncio.run(joinspam.invalidate_trust_cache(redis, tenant, "wl"))
    assert joinspam.trust_cache_key("wl", tenant) not in redis.kv
    assert joinspam.trust_cache_key("bl", tenant) in redis.kv

    asyncio.run(joinspam.invalidate_trust_cache(redis, tenant))
    assert redis.kv == {}


def test_whitelist_delete_invalidates_cache(monkeypatch) -> None:
    import types

    tenant = types.SimpleNamespace(id=_tenant_id())
    actor = types.SimpleNamespace(user_id=uuid.uuid4())
    row = RegionalWhitelist(tenant_id=tenant.id, external_user_id=42)
    session = _FakeSession([row])
    redis = _FakeRedis()
    calls: list[tuple] = []

    async def _rec(*args):
        calls.append(args)

    monkeypatch.setattr(region_api, "invalidate_trust_cache", _rec)
    asyncio.run(region_api.delete_whitelist(
        uuid.uuid4(), actor, tenant, session, redis,
    ))
    assert calls == [(redis, tenant.id, "wl")]
    assert session.deleted == [row]


def test_blacklist_create_invalidates_cache(monkeypatch) -> None:
    import types

    tenant = types.SimpleNamespace(id=_tenant_id(), settings={})
    actor = types.SimpleNamespace(user_id=uuid.uuid4())
    session = _FakeSession([None])  # дубля в blacklist нет
    redis = _FakeRedis()
    calls: list[tuple] = []

    async def _rec(*args):
        calls.append(args)

    monkeypatch.setattr(region_api, "invalidate_trust_cache", _rec)
    row = asyncio.run(region_api.create_blacklist(
        region_api.BlacklistCreate(external_user_id=42, reason="скам"),
        actor, tenant, session, redis,
    ))
    assert row.external_user_id == 42
    assert calls == [(redis, tenant.id, "bl")]


# ── Redis недоступен: fallback на БД + error-лог ─────────────────────────


def test_redis_down_falls_back_to_db_and_logs(monkeypatch) -> None:
    # Клиент Redis есть, но соединение падает: списки читаем из БД,
    # окно не считаем, потерю фиксируем error-событием со счётчиком.
    redis = _FakeRedis(down=True)
    factory = _SessionFactory([[None, None]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    with capture_logs() as logs:
        out = asyncio.run(_call(redis, _tenant_id(), 42, -1001))

    assert out["outcome"] == "skipped_redis_error"
    assert len(factory.sessions) == 1  # списки всё-таки проверены в БД
    failed = [e for e in logs if e["event"] == "user_added.joinspam_failed"]
    assert failed and failed[-1]["reason"] == "redis_error"
    assert failed[-1]["failure_count"] >= 1


def test_redis_down_whitelist_still_works_from_db(monkeypatch) -> None:
    # Redis недоступен, но whitelist работает: субъект 42 доверенный
    redis = _FakeRedis(down=True)
    factory = _SessionFactory([[[42]]])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)

    with capture_logs() as logs:
        out = asyncio.run(_call(redis, _tenant_id(), 42, -1001))

    assert out["outcome"] == "whitelisted"
    assert not [e for e in logs if e["event"] == "user_added.joinspam_failed"]


# ── Гонка дедупа открытых инцидентов ─────────────────────────────────────


def test_incident_insert_race_updates_winner(monkeypatch) -> None:
    # Оба поллера прошли дедуп-проверку, но второй INSERT падает на
    # уникальном частичном индексе (uq_joinspam_open_subject) → откат ветки
    # и обновление инцидента, созданного победителем.
    existing = JoinSpamIncident(
        tenant_id=_tenant_id(), external_user_id=42, user_name="Скамер",
        chat_ids=[], chats_count=0, window_minutes=10, status="open",
    )
    race_session = _FakeSession(
        [None, existing],
        commit_error=IntegrityError(
            "INSERT INTO join_spam_incident", {}, Exception("uq_joinspam_open_subject"),
        ),
    )
    factory = _SessionFactory([[None, None], race_session])
    monkeypatch.setattr(joinspam, "AsyncSessionLocal", factory)
    redis = _FakeRedis()
    tenant = _tenant_id()
    settings = {"joinspam_chats_threshold": 2, "joinspam_window_minutes": 10}

    asyncio.run(_call(redis, tenant, 42, -1001, settings))
    out = asyncio.run(_call(redis, tenant, 42, -1002, settings))

    assert out["outcome"] == "incident_updated"
    assert out["incident_id"] == str(existing.id)
    assert existing.chats_count == 2
    assert race_session.rollbacks == 1
