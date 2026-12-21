"""Идемпотентный seed для Emergency (тенант `demo`).

Перекладывает существующий YAML-конфиг `app/seed/emergency.yaml` в БД:
- EmergencyContact: 7 записей (102/103/101/104/112 + EDDS/ADS_UK как pending).
- Topic + Trigger: «Нарушение тишины» и «Коммунальная авария».
- AuditLog: запись 'seed.emergency'.

Запуск:
    docker compose exec web python -m app.scripts.seed_emergency
"""

from __future__ import annotations

import asyncio
import re
from datetime import time
from pathlib import Path

import structlog
import yaml
from sqlalchemy import select

from app.db.models.core import AuditLog, Tenant
from app.db.models.emergency import (
    EmergencyContact,
    MatchMode,
    ServiceType,
    Topic,
    Trigger,
)
from app.db.session import AsyncSessionLocal

log = structlog.get_logger()

TENANT_SLUG = "demo"
YAML_PATH = Path("app/seed/emergency.yaml")


def _parse_time(s: str | None) -> time | None:
    if not s:
        return None
    if not re.fullmatch(r"\d{2}:\d{2}", s):
        raise ValueError(f"bad time format: {s!r}")
    hh, mm = s.split(":")
    return time(int(hh), int(mm))


def _service_type(raw: str | None) -> ServiceType:
    if not raw:
        return ServiceType.other
    try:
        return ServiceType(raw)
    except ValueError:
        return ServiceType.other


async def run() -> None:
    cfg = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
    contacts_cfg = cfg.get("contacts") or []
    topics_cfg = cfg.get("topics") or []

    async with AsyncSessionLocal() as session:
        async with session.begin():
            tenant = (
                await session.execute(select(Tenant).where(Tenant.slug == TENANT_SLUG))
            ).scalar_one_or_none()
            if tenant is None:
                raise RuntimeError(f"Tenant {TENANT_SLUG!r} not found. Run seed_demo first.")

            # 1) Contacts: upsert по (tenant_id, code).
            contacts_created = 0
            contacts_updated = 0
            for c in contacts_cfg:
                code = c["code"]
                existing = (
                    await session.execute(
                        select(EmergencyContact).where(
                            EmergencyContact.tenant_id == tenant.id,
                            EmergencyContact.code == code,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        EmergencyContact(
                            tenant_id=tenant.id,
                            code=code,
                            name=c.get("name") or code,
                            phone=c.get("phone") or "",
                            service_type=_service_type(c.get("service_type")),
                            priority=int(c.get("priority", 100)),
                            active=bool(c.get("active", True)),
                        )
                    )
                    contacts_created += 1
                else:
                    existing.name = c.get("name") or existing.name
                    existing.phone = c.get("phone") or existing.phone
                    existing.service_type = _service_type(c.get("service_type"))
                    existing.priority = int(c.get("priority", existing.priority))
                    existing.active = bool(c.get("active", existing.active))
                    contacts_updated += 1
            log.info(
                "seed.emergency.contacts",
                created=contacts_created, updated=contacts_updated,
            )

            # 2) Topics + triggers: upsert по (tenant_id, name). Триггеры перезаливаются.
            topics_created = 0
            topics_updated = 0
            triggers_total = 0
            for t in topics_cfg:
                name = t["name"]
                tw = t.get("time_window")
                start = _parse_time(tw[0]) if tw else None
                end = _parse_time(tw[1]) if tw else None

                existing = (
                    await session.execute(
                        select(Topic).where(
                            Topic.tenant_id == tenant.id,
                            Topic.name == name,
                        )
                    )
                ).scalar_one_or_none()

                if existing is None:
                    topic = Topic(
                        tenant_id=tenant.id,
                        name=name,
                        response_template=t["response_template"],
                        priority=int(t.get("priority", 100)),
                        cooldown_seconds=int(t.get("cooldown_seconds", 600)),
                        time_window_start=start,
                        time_window_end=end,
                        active=bool(t.get("active", True)),
                    )
                    session.add(topic)
                    await session.flush()
                    topics_created += 1
                else:
                    topic = existing
                    topic.response_template = t["response_template"]
                    topic.priority = int(t.get("priority", topic.priority))
                    topic.cooldown_seconds = int(t.get("cooldown_seconds", topic.cooldown_seconds))
                    topic.time_window_start = start
                    topic.time_window_end = end
                    topic.active = bool(t.get("active", topic.active))
                    for tr in list(topic.triggers):
                        await session.delete(tr)
                    await session.flush()
                    topics_updated += 1

                for tr_cfg in t.get("triggers") or []:
                    phrase = tr_cfg["phrase"].lower()
                    mode_raw = tr_cfg.get("match_mode", "substring")
                    try:
                        mode = MatchMode(mode_raw)
                    except ValueError:
                        mode = MatchMode.substring
                    session.add(
                        Trigger(
                            topic_id=topic.id,
                            phrase=phrase,
                            match_mode=mode,
                            min_similarity=tr_cfg.get("min_similarity"),
                            active=bool(tr_cfg.get("active", True)),
                        )
                    )
                    triggers_total += 1
            log.info(
                "seed.emergency.topics",
                created=topics_created, updated=topics_updated, triggers=triggers_total,
            )

            session.add(
                AuditLog(
                    tenant_id=tenant.id,
                    action="seed.emergency",
                    target_type="seed",
                    target_id="emergency",
                    payload={
                        "contacts_created": contacts_created,
                        "contacts_updated": contacts_updated,
                        "topics_created": topics_created,
                        "topics_updated": topics_updated,
                        "triggers_total": triggers_total,
                    },
                )
            )

        log.info("seed.emergency.done", tenant_id=str(tenant.id))


if __name__ == "__main__":
    asyncio.run(run())
