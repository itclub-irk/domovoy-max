"""Сидинг дефолтной конфигурации для нового тенанта.

Используется при POST /tenants с флагами seed_*. Идемпотентен:
повторный запуск ничего не дублирует.

Что сидит:
- seed_moderation_defaults: ModerationPolicy (tenant-scope) + ProfanityDict
  (загружается из app/seed/profanity_ru.txt, ~1304 слова).
- seed_emergency_defaults: EmergencyContact (национальные номера 101/102/
  103/104/112, EDDS/ADS_UK — placeholder pending) + 2 темы с триггерами.

Все операции выполняются в переданной session, commit делает вызывающий код
(чтобы создание тенанта + сидинг было одной транзакцией).
"""

from __future__ import annotations

import uuid
from datetime import time
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.emergency import (
    EmergencyContact,
    MatchMode,
    ServiceType,
    Topic,
    Trigger,
)
from app.db.models.moderation import (
    CounterPeriod,
    ModerationPolicy,
    PolicyScope,
    ProfanityDict,
)
from app.moderation import normalize_text

log = structlog.get_logger()


DICT_PATH = Path("app/seed/profanity_ru.txt")

DEFAULT_MUTE_SCALE = {
    "1": {"action": "warn"},
    "2": {"action": "mute", "duration_minutes": 60},
    "3": {"action": "mute", "duration_minutes": 720},
    "4": {"action": "mute", "duration_minutes": None},
}


_DEFAULT_CONTACTS: list[dict] = [
    {"code": "POLICE_102",     "name": "Полиция",                 "phone": "102",     "service_type": ServiceType.police,           "priority": 50,  "active": True},
    {"code": "AMBULANCE_103",  "name": "Скорая",                  "phone": "103",     "service_type": ServiceType.ambulance,        "priority": 50,  "active": True},
    {"code": "FIRE_101",       "name": "Пожарная",                "phone": "101",     "service_type": ServiceType.fire,             "priority": 50,  "active": True},
    {"code": "GAS_104",        "name": "Газовая служба",          "phone": "104",     "service_type": ServiceType.gas,              "priority": 50,  "active": True},
    {"code": "EMERGENCY_112",  "name": "Единая служба спасения",  "phone": "112",     "service_type": ServiceType.emergency_united, "priority": 50,  "active": True},
    {"code": "EDDS",           "name": "ЕДДС муниципалитета",     "phone": "pending", "service_type": ServiceType.edds,             "priority": 100, "active": False},
    {"code": "ADS_UK",         "name": "АДС УК",                  "phone": "pending", "service_type": ServiceType.utility,          "priority": 100, "active": False},
]


_DEFAULT_TOPICS: list[dict] = [
    {
        "name": "Нарушение тишины",
        "priority": 50,
        "cooldown_seconds": 600,
        "time_window": None,
        "response_template": "\U0001F515 Нарушение тишины:\nПолиция — 102\nЕДДС — {contact:EDDS}\n",
        "triggers": [
            {"phrase": "громкая музыка", "match_mode": MatchMode.substring},
            {"phrase": "шумят",          "match_mode": MatchMode.substring},
            {"phrase": "орут",           "match_mode": MatchMode.substring},
            {"phrase": "громко",         "match_mode": MatchMode.substring},
        ],
    },
    {
        "name": "Аварийные ситуации",
        "priority": 100,
        "cooldown_seconds": 600,
        "time_window": None,
        "response_template": (
            "\U0001F6A8 Коммунальная авария:\nАДС УК — {contact:ADS_UK}\n"
            "ЕДДС — {contact:EDDS}\nЕдиная служба спасения — 112\n"
        ),
        "triggers": [
            {"phrase": "прорыв",   "match_mode": MatchMode.substring},
            {"phrase": "топит",    "match_mode": MatchMode.substring},
            {"phrase": "затопило", "match_mode": MatchMode.substring},
            {"phrase": "течь",     "match_mode": MatchMode.substring},
            {"phrase": "авария",   "match_mode": MatchMode.substring},
        ],
    },
]


async def seed_moderation_defaults(
    session: AsyncSession, tenant_id: uuid.UUID,
) -> dict:
    """ModerationPolicy + ProfanityDict. Возвращает счётчики."""
    policy = (await session.execute(
        select(ModerationPolicy).where(
            ModerationPolicy.tenant_id == tenant_id,
            ModerationPolicy.scope == PolicyScope.tenant,
            ModerationPolicy.chat_id.is_(None),
        )
    )).scalar_one_or_none()
    policy_created = False
    if policy is None:
        policy = ModerationPolicy(
            tenant_id=tenant_id,
            scope=PolicyScope.tenant,
            chat_id=None,
            period=CounterPeriod.month,
            mute_scale=DEFAULT_MUTE_SCALE,
            shadow_mode=False,
            active=True,
        )
        session.add(policy)
        await session.flush()
        policy_created = True

    words_in_db = 0
    if DICT_PATH.exists():
        lines = DICT_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        raw_words = [w.strip() for w in lines if w.strip()]
        normalized = {normalize_text(w) for w in raw_words}
        normalized.discard("")
        words = sorted(w for w in normalized if len(w) >= 3)
        if words:
            stmt = (
                pg_insert(ProfanityDict)
                .values([
                    {"tenant_id": tenant_id, "word": w, "severity": 1}
                    for w in words
                ])
                .on_conflict_do_nothing(constraint="uq_profanity_tenant_word")
            )
            await session.execute(stmt)

        rows = (await session.execute(
            select(ProfanityDict).where(ProfanityDict.tenant_id == tenant_id)
        )).scalars().all()
        words_in_db = len(rows)

    log.info("tenant_seed.moderation", tenant_id=str(tenant_id),
             policy_created=policy_created, words=words_in_db)
    return {"policy_created": policy_created, "profanity_words": words_in_db}


async def seed_emergency_defaults(
    session: AsyncSession, tenant_id: uuid.UUID,
) -> dict:
    """Контакты + темы + триггеры. Возвращает счётчики."""
    contacts_created = 0
    for c in _DEFAULT_CONTACTS:
        existing = (await session.execute(
            select(EmergencyContact).where(
                EmergencyContact.tenant_id == tenant_id,
                EmergencyContact.code == c["code"],
            )
        )).scalar_one_or_none()
        if existing is None:
            session.add(EmergencyContact(
                tenant_id=tenant_id,
                code=c["code"],
                name=c["name"],
                phone=c["phone"],
                service_type=c["service_type"],
                priority=c["priority"],
                active=c["active"],
            ))
            contacts_created += 1

    topics_created = 0
    triggers_created = 0
    for t in _DEFAULT_TOPICS:
        existing = (await session.execute(
            select(Topic).where(
                Topic.tenant_id == tenant_id,
                Topic.name == t["name"],
            )
        )).scalar_one_or_none()
        if existing is not None:
            continue

        tw = t.get("time_window")
        start = time(*map(int, tw[0].split(":"))) if tw else None
        end = time(*map(int, tw[1].split(":"))) if tw else None

        topic = Topic(
            tenant_id=tenant_id,
            name=t["name"],
            response_template=t["response_template"],
            priority=t["priority"],
            cooldown_seconds=t["cooldown_seconds"],
            time_window_start=start,
            time_window_end=end,
            active=True,
        )
        session.add(topic)
        await session.flush()
        topics_created += 1

        for tr in t["triggers"]:
            session.add(Trigger(
                topic_id=topic.id,
                phrase=tr["phrase"],
                match_mode=tr["match_mode"],
                active=True,
            ))
            triggers_created += 1

    await session.flush()
    log.info("tenant_seed.emergency", tenant_id=str(tenant_id),
             contacts=contacts_created, topics=topics_created, triggers=triggers_created)
    return {
        "emergency_contacts": contacts_created,
        "emergency_topics": topics_created,
        "emergency_triggers": triggers_created,
    }
