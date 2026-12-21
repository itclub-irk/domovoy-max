"""Идемпотентный seed для модерации (тенант `demo`).

Создаёт/обновляет:
- ModerationPolicy: tenant-scope, period=month, стандартная шкала мутов.
- ProfanityDict: загружает слова из `app/seed/profanity_ru.txt`. Дубликаты пропускает.
- AuditLog: запись 'seed.moderation'.

Запуск:
    docker compose exec web python -m app.scripts.seed_moderation
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.models.core import AuditLog, Tenant
from app.db.models.moderation import (
    CounterPeriod,
    ModerationPolicy,
    PolicyScope,
    ProfanityDict,
)
from app.db.session import AsyncSessionLocal
from app.moderation import normalize_text

log = structlog.get_logger()

TENANT_SLUG = "demo"
DICT_PATH = Path("app/seed/profanity_ru.txt")

DEFAULT_MUTE_SCALE = {
    "1": {"action": "warn"},
    "2": {"action": "mute", "duration_minutes": 60},
    "3": {"action": "mute", "duration_minutes": 720},
    "4": {"action": "mute", "duration_minutes": None},  # бессрочно
}


async def run() -> None:
    async with AsyncSessionLocal() as session:
        async with session.begin():
            tenant = (
                await session.execute(select(Tenant).where(Tenant.slug == TENANT_SLUG))
            ).scalar_one_or_none()
            if tenant is None:
                raise RuntimeError(
                    f"Tenant {TENANT_SLUG!r} not found. Run `seed_demo` first."
                )

            # 1) ModerationPolicy (tenant-scope) — upsert
            policy = (
                await session.execute(
                    select(ModerationPolicy).where(
                        ModerationPolicy.tenant_id == tenant.id,
                        ModerationPolicy.scope == PolicyScope.tenant,
                        ModerationPolicy.chat_id.is_(None),
                    )
                )
            ).scalar_one_or_none()
            policy_created = False
            if policy is None:
                policy = ModerationPolicy(
                    tenant_id=tenant.id,
                    scope=PolicyScope.tenant,
                    chat_id=None,
                    period=CounterPeriod.month,
                    mute_scale=DEFAULT_MUTE_SCALE,
                    shadow_mode=False,
                    active=True,
                )
                session.add(policy)
                policy_created = True
                log.info("seed.moderation.policy.created", tenant_id=str(tenant.id))
            else:
                log.info("seed.moderation.policy.exists", tenant_id=str(tenant.id), id=str(policy.id))

            # 2) ProfanityDict — массовая загрузка слов из файла с ON CONFLICT DO NOTHING
            lines = DICT_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            raw_words = [w.strip() for w in lines if w.strip()]
            normalized = {normalize_text(w) for w in raw_words}
            normalized.discard("")
            words = sorted(w for w in normalized if len(w) >= 3)

            if words:
                stmt = (
                    pg_insert(ProfanityDict)
                    .values([
                        {"tenant_id": tenant.id, "word": w, "severity": 1}
                        for w in words
                    ])
                    .on_conflict_do_nothing(constraint="uq_profanity_tenant_word")
                )
                await session.execute(stmt)

            # Реальное количество слов теперь в БД
            inserted_count = (
                await session.execute(
                    select(ProfanityDict).where(ProfanityDict.tenant_id == tenant.id)
                )
            ).scalars().all()
            log.info(
                "seed.moderation.dictionary",
                tenant_id=str(tenant.id),
                attempted=len(words),
                in_db=len(inserted_count),
            )

            session.add(
                AuditLog(
                    tenant_id=tenant.id,
                    action="seed.moderation",
                    target_type="seed",
                    target_id="moderation",
                    payload={
                        "policy_created": policy_created,
                        "dictionary_attempted": len(words),
                        "dictionary_in_db": len(inserted_count),
                    },
                )
            )

        log.info("seed.moderation.done", tenant_id=str(tenant.id))


if __name__ == "__main__":
    asyncio.run(run())
