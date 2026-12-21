"""Сервис модерации с источником данных в БД (Module 1 из ТЗ).

В отличие от PoC `app/moderation.py` (in-memory из файла), этот сервис:
- читает словарь из таблицы `profanity_dict` для конкретного тенанта;
- читает политику из `moderation_policy` (period / mute_scale / shadow);
- при срабатывании пишет `Violation`, обновляет `MuteState`, применяет санкции
  по прогрессивной шкале (warn → mute 1h → mute 12h → бессрочно).

PoC-сервис `app/moderation.py` остаётся как зависимость для нормализации
текста — `normalize_text` / `squash_text` переиспользуются.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.moderation import (
    CounterPeriod,
    ModerationPolicy,
    MuteState,
    PolicyScope,
    ProfanityDict,
    Violation,
    ViolationKind,
    Whitelist,
)
from app.db.session import AsyncSessionLocal
from app.moderation import _has_bypass_chars, normalize_text, squash_text, strip_urls

if TYPE_CHECKING:
    from redis.asyncio import Redis

log = structlog.get_logger()


@dataclass
class SanctionResult:
    level: int
    action: str  # 'warn' | 'mute' | 'shadow' | 'whitelisted'
    mute_until: datetime | None
    duration_minutes: int | None


@dataclass
class _TenantCache:
    words: tuple[str, ...]
    policy: ModerationPolicy | None


async def _get_or_create_mute_state(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    chat_id: uuid.UUID,
    external_user_id: int,
    now: datetime,
) -> MuteState:
    """Найти MuteState пары (чат, участник) или создать его без гонки вставок.

    Два параллельных события по одному участнику могут одновременно не найти
    строку и оба пойти на INSERT — второй упадёт на `uq_mute_chat_user`.
    Вставка идёт в savepoint: конфликт откатывает только её, внешняя
    транзакция вызывающего остаётся живой, после чего строка перечитывается.
    """
    stmt = select(MuteState).where(
        MuteState.chat_id == chat_id,
        MuteState.external_user_id == external_user_id,
    )
    mute = (await session.execute(stmt)).scalar_one_or_none()
    if mute is not None:
        return mute

    mute = MuteState(
        tenant_id=tenant_id,
        chat_id=chat_id,
        external_user_id=external_user_id,
        level=0,
        lifetime_count=0,
        month_count=0,
        month_anchor=now.strftime("%Y-%m"),
        week_count=0,
        week_anchor=iso_week_anchor(now),
    )
    nested = await session.begin_nested()
    try:
        session.add(mute)
        await session.flush()
    except IntegrityError:
        # Проиграли гонку: строку уже создал параллельный запрос.
        await nested.rollback()
        return (await session.execute(stmt)).scalar_one()
    await nested.commit()
    return mute


async def is_user_whitelisted(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    chat_id: uuid.UUID,
    external_user_id: int,
) -> bool:
    """Пользователь в whitelist: либо tenant-wide, либо именно по этому чату."""
    row = (
        await session.execute(
            select(Whitelist.id).where(
                Whitelist.tenant_id == tenant_id,
                Whitelist.external_user_id == external_user_id,
                (Whitelist.chat_id.is_(None)) | (Whitelist.chat_id == chat_id),
            ).limit(1)
        )
    ).first()
    return row is not None


class DbModerationService:
    """Один экземпляр на процесс. Кэширует словарь+политику по tenant_id."""

    def __init__(self) -> None:
        self._cache: dict[uuid.UUID, _TenantCache] = {}

    async def _load(self, session: AsyncSession, tenant_id: uuid.UUID) -> _TenantCache:
        words = (
            await session.execute(
                select(ProfanityDict.word).where(ProfanityDict.tenant_id == tenant_id)
            )
        ).scalars().all()
        policy = (
            await session.execute(
                select(ModerationPolicy).where(
                    ModerationPolicy.tenant_id == tenant_id,
                    ModerationPolicy.scope == PolicyScope.tenant,
                    ModerationPolicy.chat_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        cache = _TenantCache(words=tuple(sorted(set(words))), policy=policy)
        self._cache[tenant_id] = cache
        log.info(
            "moderation_db.cache.loaded",
            tenant_id=str(tenant_id),
            words=len(cache.words),
            policy_active=(policy.active if policy else None),
            shadow=(policy.shadow_mode if policy else None),
            period=(policy.period.value if policy else None),
        )
        return cache

    async def ensure_loaded(self, tenant_id: uuid.UUID) -> _TenantCache:
        cached = self._cache.get(tenant_id)
        if cached is not None:
            return cached
        async with AsyncSessionLocal() as s:
            return await self._load(s, tenant_id)

    async def invalidate(self, tenant_id: uuid.UUID) -> None:
        self._cache.pop(tenant_id, None)

    def find_matches(self, text: str, words: tuple[str, ...], limit: int = 5) -> list[str]:
        """Поиск матчей.

        Стратегия:
        0. **Стрипаем URL/домены/email** — они не речь, а артефакты сообщения.
        1. **Prefix-match по словам нормализованного текста**: каждое слово
           проверяется — начинается ли оно с какого-то корня словаря. Это
           убирает substring-FP («плохо» содержит «лох» → больше не матчит).
        2. **Anti-bypass через squash — потокенно**: squash применяется только к
           тем whitespace-токенам, что сами содержат разделители внутри букв
           (`х_у_й`, `х-у-й`, `х*у*й`). Глобальный squash всего текста НЕ делаем —
           иначе склейка соседних чистых слов даёт FP («сверху или» → «хуи»).
        """
        text = strip_urls(text)
        norm = normalize_text(text)
        squashed = squash_text(text)
        if not norm and not squashed:
            return []

        hits: list[str] = []
        seen: set[str] = set()

        # Phase 1: prefix-match по словам
        if norm:
            for tw in norm.split():
                if not tw:
                    continue
                for w in words:
                    if w in seen:
                        continue
                    if tw.startswith(w):
                        hits.append(w)
                        seen.add(w)
                        if len(hits) >= limit:
                            return hits

        # Phase 2: squash-substring — ПОТОКЕННО. Squash применяем только к тем
        # whitespace-токенам, которые сами содержат bypass-разделители («х-у-й»,
        # «х_у_й», «х/у/й»). Раньше squash склеивал ВЕСЬ текст (убирал пробелы) и
        # ловил корни на стыке соседних чистых слов — реальный FP: «сверху или» →
        # «сверхуили» → «хуи», «генеральному директору» → «муди». Один легитимный
        # жёсткий разделитель («жилое/нежилое», «и/или») запускал это на весь текст.
        for tok in text.split():
            if not _has_bypass_chars(tok):
                continue
            sq = squash_text(tok)
            if not sq:
                continue
            for w in words:
                if w in seen:
                    continue
                if w in sq:
                    hits.append(w)
                    seen.add(w)
                    if len(hits) >= limit:
                        return hits

        return hits

    async def _is_whitelisted(
        self,
        session: AsyncSession,
        *,
        tenant_id: uuid.UUID,
        chat_id: uuid.UUID,
        external_user_id: int,
    ) -> bool:
        return await is_user_whitelisted(
            session,
            tenant_id=tenant_id,
            chat_id=chat_id,
            external_user_id=external_user_id,
        )

    async def record_and_sanction(
        self,
        *,
        tenant_id: uuid.UUID,
        chat_id: uuid.UUID,
        external_user_id: int,
        external_message_id: str,
        hits: list[str],
        ts: datetime,
        message_text: str | None = None,
        author_name: str | None = None,
        author_username: str | None = None,
    ) -> SanctionResult | None:
        """Записать Violation и определить санкцию по политике.

        Возвращает None, если запись отвергнута unique-constraint (повтор webhook).
        """
        cache = await self.ensure_loaded(tenant_id)
        policy = cache.policy
        if policy is None or not policy.active:
            log.warning("moderation_db.policy_missing_or_inactive", tenant_id=str(tenant_id))
            return None

        async with AsyncSessionLocal() as s:
            async with s.begin():
                whitelisted = await self._is_whitelisted(
                    s, tenant_id=tenant_id, chat_id=chat_id, external_user_id=external_user_id
                )

                # 1) Violation insert (idempotent через unique)
                insert_stmt = (
                    pg_insert(Violation)
                    .values(
                        tenant_id=tenant_id,
                        chat_id=chat_id,
                        external_user_id=external_user_id,
                        external_message_id=external_message_id,
                        matched=hits,
                        kind=ViolationKind.profanity.value,
                        severity=1,
                        whitelisted=whitelisted,
                        ts=ts,
                        action_taken=None,
                        level=None,
                        message_text=message_text,
                        author_name=author_name,
                        author_username=author_username,
                    )
                    .on_conflict_do_nothing(constraint="uq_violation_chat_msg")
                    .returning(Violation.id)
                )
                v_id_row = (await s.execute(insert_stmt)).first()
                if v_id_row is None:
                    # дубликат webhook — ничего не делаем
                    return None
                v_id = v_id_row[0]

                if whitelisted:
                    # лог уже записан с whitelisted=True; санкций нет.
                    await s.execute(
                        Violation.__table__.update()
                        .where(Violation.id == v_id)
                        .values(action_taken="whitelisted")
                    )
                    return SanctionResult(
                        level=0, action="whitelisted", mute_until=None, duration_minutes=None
                    )

                if policy.shadow_mode:
                    await s.execute(
                        Violation.__table__.update()
                        .where(Violation.id == v_id)
                        .values(action_taken="shadow", level=None)
                    )
                    return SanctionResult(
                        level=0, action="shadow", mute_until=None, duration_minutes=None
                    )

                # 2) Update / create MuteState — считаем нарушение
                mute = await _get_or_create_mute_state(
                    s,
                    tenant_id=tenant_id,
                    chat_id=chat_id,
                    external_user_id=external_user_id,
                    now=ts,
                )

                # переключение месячного и недельного якорей + инкремент
                bump_counters(mute, ts)

                # 3) Выбор уровня санкции
                count = _count_for_period(mute, policy.period)
                level = min(count, 4)
                rule = (policy.mute_scale or {}).get(str(level)) or {"action": "warn"}
                action = rule.get("action", "warn")

                mute_until: datetime | None = None
                duration_minutes: int | None = None
                if action == "mute":
                    duration_minutes = rule.get("duration_minutes")
                    if duration_minutes is not None:
                        mute_until = ts + timedelta(minutes=int(duration_minutes))
                    mute.mute_until = mute_until
                    mute.level = level
                elif action == "ban":
                    # бан = исключение из чата; level >= 4 при mute_until IS NULL
                    # трактуется как действующая бессрочная санкция
                    mute.level = level
                # warn: мута нет — level не поднимаем, иначе (NULL, level > 0)
                # превратится в ложный «бессрочный мут» (см. mute_semantics)

                # 4) Обновляем Violation: action_taken + level
                if action == "warn":
                    action_taken = "warn"
                elif action == "ban":
                    action_taken = "ban"
                else:
                    action_taken = f"mute_{duration_minutes}m" if duration_minutes else "mute_inf"
                await s.execute(
                    Violation.__table__.update()
                    .where(Violation.id == v_id)
                    .values(action_taken=action_taken, level=level)
                )

        # 5) Redis-зеркало мута сюда НЕ входит: ключ `mute:{external_chat_id}:{user}`
        # требует внешнего chat_id, которого сервис не знает. Зеркалит вызывающий
        # (`apply_redis_mute` в адаптере, после коммита).
        log.info(
            "moderation_db.sanctioned",
            tenant_id=str(tenant_id),
            chat_id=str(chat_id),
            user_id=external_user_id,
            level=level,
            action=action_taken,
            count=count,
            period=policy.period.value,
        )

        # 6) Audit-log: автоматическая блокировка модератором
        try:
            from app.services.audit_service import write_audit_autocommit
            audit_action = (
                "mute.apply" if action == "mute"
                else "member.ban" if action == "ban"
                else "violation.warn"
            )
            await write_audit_autocommit(
                tenant_id=tenant_id, actor_user_id=None,  # system
                action=audit_action,
                target_type="mute", target_id=str(mute.id),
                payload={
                    "chat_id": str(chat_id),
                    "external_user_id": external_user_id,
                    "level": level,
                    "action_taken": action_taken,
                    "matched": hits,
                    "author_name": author_name,
                    "author_username": author_username,
                    "violation_id": str(v_id),
                    "duration_minutes": duration_minutes,
                    "mute_until": mute_until.isoformat() if mute_until else None,
                },
            )
        except Exception as exc:
            log.warning("moderation_db.audit_write_failed", error=str(exc))

        return SanctionResult(
            level=level, action=action,
            mute_until=mute_until, duration_minutes=duration_minutes,
        )


def _count_for_period(mute: MuteState, period: CounterPeriod) -> int:
    if period == CounterPeriod.lifetime:
        return mute.lifetime_count
    if period == CounterPeriod.month:
        return mute.month_count
    if period == CounterPeriod.week:
        return mute.week_count
    return mute.lifetime_count


def iso_week_anchor(ts: datetime) -> str:
    """Якорь ISO-недели (`ts` в UTC — как приходит из webhook).

    ISO 8601: неделя 1 — та, что содержит первый четверг года; год в якоре —
    ISO-год, поэтому 2027-01-01 (пятница) относится к "2026-W53" и сброса
    на границе календарного года не происходит.
    """
    iso = ts.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def roll_period_counters(mute: MuteState, ts: datetime) -> None:
    """Сбросить `month_count` / `week_count` при смене якоря периода.

    Счётчики живут «календарный месяц» и «ISO-неделю»; `lifetime_count` не
    сбрасывается никогда. Вызывать до инкремента текущего нарушения.
    """
    month_anchor = ts.strftime("%Y-%m")
    if mute.month_anchor != month_anchor:
        mute.month_count = 0
        mute.month_anchor = month_anchor
    week_anchor = iso_week_anchor(ts)
    if mute.week_anchor != week_anchor:
        mute.week_count = 0
        mute.week_anchor = week_anchor


def bump_counters(mute: MuteState, ts: datetime) -> None:
    """Учесть текущее нарушение: ролл якорей + инкремент всех счётчиков."""
    roll_period_counters(mute, ts)
    mute.lifetime_count += 1
    mute.month_count += 1
    mute.week_count += 1
    mute.last_violation_at = ts


async def apply_redis_mute(
    redis: "Redis",
    *,
    external_chat_id: int,
    external_user_id: int,
    mute_until: datetime | None,
    now_ts: datetime,
) -> None:
    """Утилитарный метод: зеркалит mute в Redis с правильным внешним chat_id.

    Используется адаптером после `record_and_sanction`, чтобы pre-check
    в `_on_message` (по `mute:{external_chat_id}:{user_id}`) сработал.
    """
    key = f"mute:{external_chat_id}:{external_user_id}"
    if mute_until is None:
        await redis.set(key, "1")
        return
    ttl = max(1, int((mute_until - now_ts).total_seconds()))
    await redis.setex(key, ttl, "1")


async def apply_manual_mute(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    chat_id: uuid.UUID,
    external_user_id: int,
    duration_minutes: int | None,
    reason: str | None,
    actor_user_id: uuid.UUID | None,
    audit_action: str = "mute.apply_manual",
    audit_payload_extra: dict | None = None,
) -> MuteState:
    """Ручная блокировка участника оператором/админом УК (без Violation).

    Сценарий — спам/реклама: автоматика по словарю такого не ловит, оператор
    ставит mute напрямую. Счётчики нарушений НЕ трогаем (это не нарушение по
    шкале), только выставляем `mute_until` (None = бессрочно до ручного снятия).

    Бессрочный мут помечается `level >= 1`: по правилу `mute_semantics`
    активен (NULL, level > 0), а (NULL, level = 0) — снятый мут.

    НЕ коммитит (вызывающий endpoint коммитит). Redis-зеркало — тоже на
    вызывающем (нужен external_chat_id и это должно быть после коммита),
    см. `apply_redis_mute`.
    """
    from app.services.audit_service import write_audit
    from app.services.mute_semantics import INDEFINITE_LEVEL

    now = datetime.now(tz=timezone.utc)
    mute = await _get_or_create_mute_state(
        session,
        tenant_id=tenant_id,
        chat_id=chat_id,
        external_user_id=external_user_id,
        now=now,
    )

    mute.mute_until = now + timedelta(minutes=duration_minutes) if duration_minutes else None
    if mute.mute_until is None:
        mute.level = max(mute.level, INDEFINITE_LEVEL)

    payload: dict = {
        "chat_id": str(chat_id),
        "external_user_id": external_user_id,
        "duration_minutes": duration_minutes,
        "mute_until": mute.mute_until.isoformat() if mute.mute_until else None,
        "reason": reason,
    }
    if audit_payload_extra:
        payload.update(audit_payload_extra)
    await write_audit(
        session,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=audit_action,
        target_type="mute",
        target_id=str(mute.id),
        payload=payload,
    )
    log.info(
        "moderation_db.manual_mute",
        tenant_id=str(tenant_id),
        chat_id=str(chat_id),
        user_id=external_user_id,
        duration_minutes=duration_minutes,
        action=audit_action,
    )
    return mute
