"""Хелпер для записей в audit_log.

Пишет одну запись и НЕ коммитит сессию — это делает вызывающий код, чтобы
audit-запись была в одной транзакции с основным действием (или вместе с
последующим commit). Если для действия удобнее автономная транзакция,
используй `write_audit_autocommit`.

Соглашение по action: <модуль>.<глагол>:
- mute.apply / mute.release
- violation.recorded
- broadcast.create / broadcast.cancel
- policy.update
- dictionary.add / dictionary.remove / dictionary.import
- phishing.create / phishing.update / phishing.delete
- whitelist.create / whitelist.delete
- user.create / user.update / user.reset_password
- emergency.contact_update

actor_user_id = None означает «системное действие» (бот, scheduler, modератор-движок).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.core import AuditLog
from app.db.session import AsyncSessionLocal


async def write_audit(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | None,
    actor_user_id: uuid.UUID | None,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    payload: dict[str, Any] | None = None,
    ip: str | None = None,
) -> None:
    """Добавить запись в текущую сессию (commit делает вызывающий)."""
    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            payload=payload or {},
            ip=ip,
        )
    )


async def write_audit_autocommit(
    *,
    tenant_id: uuid.UUID | None,
    actor_user_id: uuid.UUID | None,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    payload: dict[str, Any] | None = None,
    ip: str | None = None,
) -> None:
    """Открыть свою сессию, записать и закоммитить.

    Использовать в местах, где основное действие выполняется через свой
    AsyncSessionLocal (например, в moderation_db / max_adapter — там у нас
    не пробрасывается session аргументом).
    """
    async with AsyncSessionLocal() as s:
        await write_audit(
            s,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            payload=payload,
            ip=ip,
        )
        await s.commit()
