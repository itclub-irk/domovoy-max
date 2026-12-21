"""Сервис справочника экстренных служб с источником данных в БД (Module 2).

Заменяет PoC `app/emergency.py` (YAML-фaйл) при работе через адаптер.
Кэширует темы и контакты по `tenant_id`.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timezone

import structlog
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.models.emergency import (
    EmergencyContact,
    MatchMode,
    Topic,
    Trigger,
    TriggerLog,
)
from app.db.session import AsyncSessionLocal

log = structlog.get_logger()

_PLACEHOLDER_RE = re.compile(r"\{contact:([\w.]+)\}")


@dataclass
class _LoadedTrigger:
    phrase: str
    match_mode: MatchMode


@dataclass
class _LoadedTopic:
    id: uuid.UUID
    name: str
    response_template: str
    priority: int
    cooldown_seconds: int
    time_window: tuple[time, time] | None
    triggers: tuple[_LoadedTrigger, ...]

    def in_window(self, local_time: time) -> bool:
        if self.time_window is None:
            return True
        start, end = self.time_window
        if start <= end:
            return start <= local_time <= end
        return local_time >= start or local_time <= end

    def match(self, normalized_text: str) -> _LoadedTrigger | None:
        """Первое совпадение по триггерам темы.

        Исполняется только ``substring``. ``lemma``/``fuzzy`` сознательно
        пропускаются: движок их не поддерживает, а API отклоняет такие режимы
        при создании/обновлении (400), поэтому в БД их быть не должно.
        """
        for t in self.triggers:
            if t.match_mode != MatchMode.substring:
                continue
            if t.phrase in normalized_text:
                return t
        return None


@dataclass
class _TenantCache:
    topics: tuple[_LoadedTopic, ...]
    # Контакты, общие для всех ботов кабинета (bot_id IS NULL).
    shared_contacts: dict[str, EmergencyContact]
    # Переопределения по ботам: bot_id -> {code: contact}.
    bot_contacts: dict[uuid.UUID, dict[str, EmergencyContact]]

    def contacts_for(self, bot_id: uuid.UUID) -> dict[str, EmergencyContact]:
        """Действующий набор контактов для бота: общие + его переопределения.

        Пер-ботовая запись выигрывает у общей с тем же code — так у юрлица со
        своей АДС жители видят его аварийку, а федеральные номера остаются
        общими на кабинет.
        """
        overrides = self.bot_contacts.get(bot_id)
        if not overrides:
            return self.shared_contacts
        return {**self.shared_contacts, **overrides}


class DbEmergencyService:
    """Кэш тем/контактов по tenant_id.

    Кэш общий для всех инстансов (по одному адаптеру на бота) в процессе web:
    это позволяет сбрасывать его одной функцией ``invalidate_emergency()``
    из REST API после правок тем/контактов/триггеров — без доступа к
    конкретному запущенному адаптеру.

    Темы одинаковы для всех ботов кабинета, а контакты — нет: они бывают
    общими и пер-ботовыми (несколько юрлиц УК со своими АДС). Поэтому кэш
    остаётся на tenant_id (инвалидация — одна на кабинет), но внутри хранит
    оба набора, а действующий для бота отдаёт ``_TenantCache.contacts_for()``.
    """

    _cache: dict[uuid.UUID, _TenantCache] = {}

    async def ensure_loaded(self, tenant_id: uuid.UUID) -> _TenantCache:
        cached = self._cache.get(tenant_id)
        if cached is not None:
            return cached
        async with AsyncSessionLocal() as s:
            topics_rows = (
                await s.execute(
                    select(Topic)
                    .where(Topic.tenant_id == tenant_id, Topic.active.is_(True))
                    .options(selectinload(Topic.triggers))
                )
            ).scalars().all()
            contacts_rows = (
                await s.execute(
                    select(EmergencyContact).where(EmergencyContact.tenant_id == tenant_id)
                )
            ).scalars().all()
        topics = tuple(
            sorted(
                (
                    _LoadedTopic(
                        id=t.id,
                        name=t.name,
                        response_template=t.response_template,
                        priority=t.priority,
                        cooldown_seconds=t.cooldown_seconds,
                        time_window=(
                            (t.time_window_start, t.time_window_end)
                            if (t.time_window_start and t.time_window_end) else None
                        ),
                        triggers=tuple(
                            _LoadedTrigger(phrase=tr.phrase.lower(), match_mode=tr.match_mode)
                            for tr in t.triggers if tr.active
                        ),
                    )
                    for t in topics_rows
                ),
                key=lambda t: -t.priority,
            )
        )
        shared_contacts: dict[str, EmergencyContact] = {}
        bot_contacts: dict[uuid.UUID, dict[str, EmergencyContact]] = {}
        for c in contacts_rows:
            if c.bot_id is None:
                shared_contacts[c.code] = c
            else:
                bot_contacts.setdefault(c.bot_id, {})[c.code] = c
        cache = _TenantCache(
            topics=topics, shared_contacts=shared_contacts, bot_contacts=bot_contacts
        )
        self._cache[tenant_id] = cache
        unsupported = sum(
            1
            for t in topics_rows
            for tr in t.triggers
            if tr.active and tr.match_mode != MatchMode.substring
        )
        if unsupported:
            # Такие триггеры не сработают (движок их не исполняет) — это
            # видимая в логах причина «оператор настроил, а бот молчит».
            log.warning(
                "emergency_db.triggers_unsupported_mode",
                tenant_id=str(tenant_id),
                count=unsupported,
                hint="lemma/fuzzy не исполняются; API отклоняет такие режимы",
            )
        log.info(
            "emergency_db.cache.loaded",
            tenant_id=str(tenant_id),
            topics=len(topics),
            contacts=len(shared_contacts),
            bots_with_overrides=len(bot_contacts),
        )
        return cache

    async def invalidate(self, tenant_id: uuid.UUID) -> None:
        self._cache.pop(tenant_id, None)

    def find_topic(
        self,
        text: str,
        local_time: time,
        cache: _TenantCache,
    ) -> tuple[_LoadedTopic, _LoadedTrigger] | None:
        norm = (text or "").lower()
        for topic in cache.topics:
            if not topic.in_window(local_time):
                continue
            tr = topic.match(norm)
            if tr is not None:
                return topic, tr
        return None

    def render(self, template: str, contacts: dict[str, EmergencyContact]) -> str:
        def repl(m: re.Match[str]) -> str:
            ref = m.group(1)
            parts = ref.split(".", 1)
            code = parts[0]
            field = parts[1] if len(parts) > 1 else "phone"
            c = contacts.get(code)
            if c is None or not c.active:
                return "[не задано]"
            value = getattr(c, field, None)
            return value if value else "[не задано]"
        return _PLACEHOLDER_RE.sub(repl, template).rstrip()

    async def record_log(
        self,
        *,
        tenant_id: uuid.UUID,
        chat_id: uuid.UUID,
        topic_id: uuid.UUID,
        external_user_id: int,
        source_message_id: str,
        matched_phrase: str,
        status: str,
        bot_message_id: str | None = None,
        skipped_reason: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """Идемпотентно пишет TriggerLog. Возвращает False, если был дубликат."""
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        ts = ts or datetime.now(tz=timezone.utc)
        async with AsyncSessionLocal() as s:
            async with s.begin():
                stmt = (
                    pg_insert(TriggerLog)
                    .values(
                        tenant_id=tenant_id,
                        chat_id=chat_id,
                        topic_id=topic_id,
                        external_user_id=external_user_id,
                        source_message_id=source_message_id,
                        matched_phrase=matched_phrase,
                        status=status,
                        bot_message_id=bot_message_id,
                        skipped_reason=skipped_reason,
                        ts=ts,
                    )
                    .on_conflict_do_nothing(constraint="uq_emtriggerlog_chat_msg_topic")
                )
                result = await s.execute(stmt)
                return result.rowcount > 0


def invalidate_emergency(tenant_id: uuid.UUID) -> None:
    """Сбросить кэш тем/контактов тенанта.

    Вызывать из REST API после любого изменения контактов / тем / триггеров
    через UI — чтобы правки подхватились ботом немедленно, без рестарта web
    (у кэша нет TTL). Работает на общий ``DbEmergencyService._cache``.
    """
    DbEmergencyService._cache.pop(tenant_id, None)
