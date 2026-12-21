"""Тесты рантайм-антифишинга (трек «Служба ЖКХ ИО», этап 1).

Покрываем:
- матч exact / domain / regex по извлечённым из текста URL и доменам;
- неактивный паттерн не попадает в кэш;
- whitelisted-пользователь фиксируется без санкций;
- валидация опасного regex при сохранении;
- пустой mid в адаптере заменяется uuid.

Без реальной БД/Redis: сессии — фейки, SQLAlchemy/asyncpg пропускаем
через importorskip (как в остальных тестах бэкенда).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("asyncpg")

from app.db.models.moderation import PhishingKind  # noqa: E402
from app.services import phishing_db  # noqa: E402
from app.services.phishing_db import (  # noqa: E402
    DbPhishingService,
    PhishingHit,
    _compile_patterns,
    extract_candidates,
    validate_phishing_pattern,
)


# ── Фейки ────────────────────────────────────────────────────────────────


class _Result:
    def __init__(self, first=None, scalars=None):
        self._first = first
        self._scalars = list(scalars or [])

    def first(self):
        return self._first

    def scalars(self):
        return self

    def all(self):
        return list(self._scalars)


class _ScriptSession:
    def __init__(self, results):
        self._results = list(results)
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return self._results.pop(0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self


def _pattern(pattern: str, kind: PhishingKind, active: bool = True):
    return SimpleNamespace(id=uuid.uuid4(), pattern=pattern, kind=kind, active=active)


def _cache(*patterns):
    return phishing_db._TenantCache(
        patterns=_compile_patterns(patterns), loaded_at=0.0
    )


# ── Матчинг ──────────────────────────────────────────────────────────────


def test_exact_match():
    svc = DbPhishingService()
    cache = _cache(_pattern("http://evil.example/promo", PhishingKind.exact))
    hit = svc.find_match("Зайди сюда: http://evil.example/promo", cache)
    assert hit is not None
    assert hit.pattern == "http://evil.example/promo"
    assert hit.kind == PhishingKind.exact


def test_domain_match_subdomain():
    svc = DbPhishingService()
    cache = _cache(_pattern("evil.example", PhishingKind.domain))
    hit = svc.find_match("http://sub.evil.example/login", cache)
    assert hit is not None
    assert hit.fragment.lower().startswith("http://sub.evil.example")


def test_domain_no_false_positive_on_suffix():
    svc = DbPhishingService()
    cache = _cache(_pattern("evil.example", PhishingKind.domain))
    assert svc.find_match("это notevilevil.example, не то", cache) is None


def test_regex_match():
    svc = DbPhishingService()
    cache = _cache(_pattern(r"bit\.ly/\w+", PhishingKind.regex))
    hit = svc.find_match("смотри https://bit.ly/abc123", cache)
    assert hit is not None
    assert hit.kind == PhishingKind.regex


def test_no_urls_no_match():
    svc = DbPhishingService()
    cache = _cache(_pattern("evil.example", PhishingKind.domain))
    assert svc.find_match("обычное сообщение без ссылок", cache) is None


def test_extract_candidates_strips_trailing_punct():
    cands = extract_candidates("Ссылка: https://evil.example/x).")
    assert cands == ["https://evil.example/x"]


# ── Неактивные паттерны ───────────────────────────────────────────────────


def test_inactive_pattern_ignored():
    active = _pattern("evil.example", PhishingKind.domain, active=True)
    inactive = _pattern("bad.example", PhishingKind.domain, active=False)
    compiled = _compile_patterns([active, inactive])
    assert [p.pattern for p in compiled] == ["evil.example"]


# ── Валидация regex при сохранении ───────────────────────────────────────


def test_validate_safe_regex_ok():
    validate_phishing_pattern(PhishingKind.regex, r"bit\.ly/\w+")


@pytest.mark.parametrize("pattern", ["(a+)+", "(a*)*", r"(\w+\s?)+", "(a{1,3})+"])
def test_validate_unsafe_regex_rejected(pattern):
    with pytest.raises(ValueError, match="[Оо]пасн"):
        validate_phishing_pattern(PhishingKind.regex, pattern)


def test_validate_broken_regex_rejected():
    with pytest.raises(ValueError, match="regex"):
        validate_phishing_pattern(PhishingKind.regex, "[")


def test_validate_too_long_regex_rejected():
    with pytest.raises(ValueError, match="длиннее"):
        validate_phishing_pattern(PhishingKind.regex, "a" * 201)


def test_validate_domain_ok():
    validate_phishing_pattern(PhishingKind.domain, "evil.example")


def test_validate_empty_rejected():
    with pytest.raises(ValueError, match="Пустой"):
        validate_phishing_pattern(PhishingKind.exact, "   ")


# ── Whitelist / запись нарушения ─────────────────────────────────────────


def _record_kwargs(**over):
    base = dict(
        tenant_id=uuid.uuid4(),
        chat_id=uuid.uuid4(),
        external_user_id=42,
        external_message_id="m-1",
        matched=["evil.example"],
        ts=datetime.now(tz=timezone.utc),
        message_text="http://evil.example",
    )
    base.update(over)
    return base


def _patch_session(monkeypatch, results):
    session = _ScriptSession(results)
    monkeypatch.setattr(phishing_db, "AsyncSessionLocal", lambda: session)
    return session


async def _no_audit(**kwargs):
    return None


def test_record_whitelisted(monkeypatch):
    import app.services.audit_service as audit_service

    monkeypatch.setattr(audit_service, "write_audit_autocommit", _no_audit)
    violation_id = uuid.uuid4()
    session = _patch_session(
        monkeypatch,
        [_Result(first=(uuid.uuid4(),)), _Result(first=(violation_id,))],
    )
    action = asyncio.run(
        DbPhishingService().record_violation(
            **_record_kwargs(pattern_id=uuid.uuid4(), pattern="evil.example",
                             kind=PhishingKind.domain, fragment="http://evil.example")
        )
    )
    assert action == "whitelisted"
    insert_stmt = session.statements[1]
    from sqlalchemy.dialects import postgresql
    params = insert_stmt.compile(dialect=postgresql.dialect()).params
    assert params["whitelisted"] is True
    assert params["kind"] == "phishing"


def test_record_duplicate_returns_none(monkeypatch):
    _patch_session(monkeypatch, [_Result(first=None), _Result(first=None)])
    action = asyncio.run(
        DbPhishingService().record_violation(**_record_kwargs())
    )
    assert action is None


def test_record_not_whitelisted_deletes(monkeypatch):
    import app.services.audit_service as audit_service

    monkeypatch.setattr(audit_service, "write_audit_autocommit", _no_audit)
    session = _patch_session(
        monkeypatch,
        [_Result(first=None), _Result(first=(uuid.uuid4(),))],
    )
    action = asyncio.run(
        DbPhishingService().record_violation(**_record_kwargs())
    )
    assert action == "delete"
    from sqlalchemy.dialects import postgresql
    params = session.statements[1].compile(dialect=postgresql.dialect()).params
    assert params["whitelisted"] is False


# ── Адаптер: пустой mid ──────────────────────────────────────────────────


class _StubPhishing:
    def __init__(self, action="delete"):
        self.action = action
        self.captured = {}

    async def ensure_loaded(self, tenant_id):
        return SimpleNamespace(patterns=[object()])

    def find_match(self, text, cache):
        return PhishingHit(uuid.uuid4(), "evil.example", PhishingKind.domain, "http://evil.example")

    async def record_violation(self, **kwargs):
        self.captured.update(kwargs)
        return self.action


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))


class _FakeMsg:
    def __init__(self, mid):
        self.body = SimpleNamespace(mid=mid)
        self.sender = SimpleNamespace(user_id=42, first_name="Иван", last_name="Петров")
        self.deleted = False

    async def delete(self):
        self.deleted = True


def _adapter(stub):
    from app.max_adapter import MaxAdapter

    adapter = MaxAdapter.__new__(MaxAdapter)
    adapter._phishing = stub
    adapter.bot = _FakeBot()
    return adapter


def _route():
    return SimpleNamespace(
        tenant_id=uuid.uuid4(), chat_id=uuid.uuid4(), external_chat_id=-1001
    )


def test_empty_mid_generates_uuid_and_warns():
    stub = _StubPhishing()
    adapter = _adapter(stub)
    msg = _FakeMsg(mid=None)
    event = SimpleNamespace(message=msg)
    route = _route()

    handled = asyncio.run(adapter._maybe_phish(event, "http://evil.example", route, 42))

    assert handled is True
    mid = stub.captured["external_message_id"]
    assert mid and uuid.UUID(mid)  # не пустой и валидный uuid
    assert msg.deleted is True
    assert adapter.bot.sent and "фишинг" in adapter.bot.sent[0][1]


def test_present_mid_preserved():
    stub = _StubPhishing()
    adapter = _adapter(stub)
    event = SimpleNamespace(message=_FakeMsg(mid="m-777"))
    asyncio.run(adapter._maybe_phish(event, "http://evil.example", _route(), 42))
    assert stub.captured["external_message_id"] == "m-777"


def test_whitelisted_no_delete_no_warn():
    stub = _StubPhishing(action="whitelisted")
    adapter = _adapter(stub)
    msg = _FakeMsg(mid="m-1")
    event = SimpleNamespace(message=msg)

    handled = asyncio.run(adapter._maybe_phish(event, "http://evil.example", _route(), 42))

    assert handled is True
    assert msg.deleted is False
    assert adapter.bot.sent == []
