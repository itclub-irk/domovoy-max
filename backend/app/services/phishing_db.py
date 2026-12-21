"""Рантайм-фильтр фишинговых ссылок.

Заменяет ручную проверку `/moderation/phishing/test` на боевой путь адаптера:
кэширует активные `PhishingPattern` тенанта, вытаскивает URL/домены из текста
сообщения и при совпадении пишет `Violation(kind=phishing)`.

Кэш общий для всех адаптеров процесса (как у `DbEmergencyService`) — REST API
после правок паттернов сбрасывает его через `invalidate_phishing()`.
Сверху есть TTL: если веб-воркеров несколько и инвалидация не дошла до
процесса с адаптером, паттерны всё равно перечитаются.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.moderation import (
    PhishingKind,
    PhishingPattern,
    Violation,
    ViolationKind,
)
from app.db.session import AsyncSessionLocal
from app.services.moderation_db import is_user_whitelisted

log = structlog.get_logger()

# TTL кэша паттернов: страховка на случай, если инвалидация из API не дошла
# до процесса адаптера (несколько веб-воркеров).
CACHE_TTL_SEC = 60.0

# Верхняя граница длины regex-паттерна. Ограничивает масштаб возможного ReDoS.
MAX_REGEX_LEN = 200

# Regex матчим только по обрезанному URL — длинный вход не должен исполнять
# патологический движок.
MAX_MATCH_INPUT = 2048

# Группа с внутренним квантором, за которой идёт ещё один квантор: (a+)+, (a*)*,
# (a{1,3})+, (\w+\s?)+. Классическая причина катастрофического бэктрекинга.
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d*,?\d*\})(?:[^()\\]|\\.)*\)\s*"
    r"(?:[+*]|\{\d*,?\d*\})"
)

# Кандидаты URL/доменов в тексте. Лишние совпадения (file.txt) безвредны:
# срабатывание возможно только если админ занёс ровно этот домен в паттерны.
_CANDIDATE_RE = re.compile(
    r"(?ix)"
    r"(?:https?://|ftps?://|www\.)[^\s<>\"'«»]+"
    r"|\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?::\d{1,5})?"
    r"(?:/[^\s<>\"'«»]*)?"
)

_TRAILING = ".,;:!?)]}>»\"'"


@dataclass
class _LoadedPattern:
    id: uuid.UUID
    pattern: str
    kind: PhishingKind
    compiled: re.Pattern | None


@dataclass
class _TenantCache:
    patterns: tuple[_LoadedPattern, ...]
    loaded_at: float


@dataclass
class PhishingHit:
    pattern_id: uuid.UUID
    pattern: str
    kind: PhishingKind
    fragment: str


def regex_is_safe(pattern: str) -> bool:
    if not pattern or len(pattern) > MAX_REGEX_LEN:
        return False
    if _NESTED_QUANTIFIER_RE.search(pattern):
        return False
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def validate_phishing_pattern(kind: PhishingKind, pattern: str) -> None:
    """Валидирует паттерн при сохранении через CRUD API.

    Raises:
        ValueError: пустой/слишком длинный паттерн, битый или опасный regex.
    """
    pattern = (pattern or "").strip()
    if not pattern:
        raise ValueError("Пустой паттерн")
    if kind == PhishingKind.regex:
        if len(pattern) > MAX_REGEX_LEN:
            raise ValueError(f"Regex длиннее {MAX_REGEX_LEN} символов")
        if _NESTED_QUANTIFIER_RE.search(pattern):
            raise ValueError("Опасная конструкция regex (вложенные кванторы)")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"Некорректный regex: {exc}") from exc
    elif len(pattern) > 512:
        raise ValueError("Паттерн длиннее 512 символов")


def _compile_patterns(rows: Iterable[PhishingPattern]) -> tuple[_LoadedPattern, ...]:
    out: list[_LoadedPattern] = []
    for row in rows:
        if not getattr(row, "active", True):
            continue
        kind = row.kind
        compiled: re.Pattern | None = None
        if kind == PhishingKind.regex:
            if not regex_is_safe(row.pattern):
                log.warning(
                    "phishing_db.unsafe_regex_skipped",
                    pattern_id=str(row.id), pattern=row.pattern,
                )
                continue
            compiled = re.compile(row.pattern)
        out.append(_LoadedPattern(id=row.id, pattern=row.pattern, kind=kind, compiled=compiled))
    return tuple(out)


def _domain_of(value: str) -> str:
    s = (value or "").strip().lower()
    s = re.sub(r"^[a-z][a-z0-9+.-]*://", "", s)
    s = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    s = s.rsplit("@", 1)[-1]
    s = s.split(":", 1)[0]
    return s.strip(".")


def _strip_candidate(value: str) -> str:
    return value.strip().rstrip(_TRAILING)


def extract_candidates(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in _CANDIDATE_RE.finditer(text):
        cand = _strip_candidate(m.group(0))
        if not cand:
            continue
        key = cand.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    return out


def _exact_match(candidate: str, pattern: str) -> bool:
    a = _strip_candidate(candidate).lower().rstrip("/")
    b = pattern.strip().lower().rstrip("/")
    return bool(b) and a == b


class DbPhishingService:
    """Один кэш паттернов на процесс, по tenant_id."""

    _cache: dict[uuid.UUID, _TenantCache] = {}

    async def ensure_loaded(self, tenant_id: uuid.UUID) -> _TenantCache:
        now = time.monotonic()
        cached = self._cache.get(tenant_id)
        if cached is not None and (now - cached.loaded_at) < CACHE_TTL_SEC:
            return cached
        async with AsyncSessionLocal() as s:
            rows = (
                await s.execute(
                    select(PhishingPattern)
                    .where(
                        PhishingPattern.tenant_id == tenant_id,
                        PhishingPattern.active.is_(True),
                    )
                    .order_by(PhishingPattern.created_at.asc())
                )
            ).scalars().all()
        cache = _TenantCache(patterns=_compile_patterns(rows), loaded_at=now)
        self._cache[tenant_id] = cache
        log.info(
            "phishing_db.cache.loaded",
            tenant_id=str(tenant_id), patterns=len(cache.patterns),
        )
        return cache

    def invalidate(self, tenant_id: uuid.UUID) -> None:
        self._cache.pop(tenant_id, None)

    def find_match(self, text: str, cache: _TenantCache) -> PhishingHit | None:
        candidates = extract_candidates(text)
        if not candidates:
            return None
        for p in cache.patterns:
            for cand in candidates:
                if p.kind == PhishingKind.exact:
                    if _exact_match(cand, p.pattern):
                        return PhishingHit(p.id, p.pattern, p.kind, cand)
                elif p.kind == PhishingKind.domain:
                    target = _domain_of(p.pattern)
                    domain = _domain_of(cand)
                    if target and (domain == target or domain.endswith("." + target)):
                        return PhishingHit(p.id, p.pattern, p.kind, cand)
                elif p.compiled is not None:
                    try:
                        if p.compiled.search(cand[:MAX_MATCH_INPUT]):
                            return PhishingHit(p.id, p.pattern, p.kind, cand)
                    except re.error:
                        continue
        return None

    async def record_violation(
        self,
        *,
        tenant_id: uuid.UUID,
        chat_id: uuid.UUID,
        external_user_id: int,
        external_message_id: str,
        matched: list[str],
        ts: datetime,
        message_text: str | None = None,
        author_name: str | None = None,
        author_username: str | None = None,
        pattern_id: uuid.UUID | None = None,
        pattern: str | None = None,
        kind: PhishingKind | None = None,
        fragment: str | None = None,
    ) -> str | None:
        """Пишет Violation(kind=phishing). Возвращает действие или None (дубль).

        Первый этап: удаление + предупреждение, без эскалации по mute-шкале.
        Whitelisted-пользователь фиксируется в логе без санкций.
        """
        async with AsyncSessionLocal() as s:
            async with s.begin():
                whitelisted = await is_user_whitelisted(
                    s,
                    tenant_id=tenant_id,
                    chat_id=chat_id,
                    external_user_id=external_user_id,
                )
                action = "whitelisted" if whitelisted else "delete"
                stmt = (
                    pg_insert(Violation)
                    .values(
                        tenant_id=tenant_id,
                        chat_id=chat_id,
                        external_user_id=external_user_id,
                        external_message_id=external_message_id,
                        matched=matched,
                        kind=ViolationKind.phishing.value,
                        severity=2,
                        whitelisted=whitelisted,
                        action_taken=action,
                        level=None,
                        message_text=message_text,
                        author_name=author_name,
                        author_username=author_username,
                        ts=ts,
                    )
                    .on_conflict_do_nothing(constraint="uq_violation_chat_msg")
                    .returning(Violation.id)
                )
                row = (await s.execute(stmt)).first()
                if row is None:
                    return None
                violation_id = row[0]

        try:
            from app.services.audit_service import write_audit_autocommit
            await write_audit_autocommit(
                tenant_id=tenant_id, actor_user_id=None,
                action="phishing.violation",
                target_type="violation", target_id=str(violation_id),
                payload={
                    "chat_id": str(chat_id),
                    "external_user_id": external_user_id,
                    "pattern_id": str(pattern_id) if pattern_id else None,
                    "pattern": pattern,
                    "kind": kind.value if kind else None,
                    "fragment": fragment,
                    "matched": matched,
                    "whitelisted": whitelisted,
                },
            )
        except Exception as exc:
            log.warning("phishing_db.audit_write_failed", error=str(exc))

        log.info(
            "phishing_db.violation",
            tenant_id=str(tenant_id), chat_id=str(chat_id),
            user_id=external_user_id, pattern_id=str(pattern_id) if pattern_id else None,
            whitelisted=whitelisted,
        )
        return action


def invalidate_phishing(tenant_id: uuid.UUID) -> None:
    """Сбросить кэш паттернов тенанта (вызывать из CRUD API)."""
    DbPhishingService._cache.pop(tenant_id, None)
