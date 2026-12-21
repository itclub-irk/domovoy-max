"""Одноразовая отправка сообщений в MAX от имени бота из контекста API.

Используется в эндпоинтах админки, когда нужно «дать боту слово» в ответ
на действие в UI (одобрение чата, разрешение/отказ по заявке на разблокировку).

Не путать с `MaxAdapter` — тот живёт постоянно и обрабатывает входящие
сообщения. Здесь же — короткий цикл: расшифровать токен, отправить, закрыть.
"""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crypto import decrypt
from app.db.models.core import Bot

log = structlog.get_logger()


async def send_bot_text(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    chat_id_ext: int,
    text: str,
    log_kind: str = "admin_notify",
) -> bool:
    """Отправить сообщение в чат от имени бота. Best-effort.

    Возвращает True при успехе, False — при любой ошибке. Лог пишет всегда.
    Не бросает исключений: вызывающий продолжает свою транзакцию даже если
    MAX недоступен.
    """
    bot_row = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot_row is None or not bot_row.token_encrypted:
        log.warning("bot_messenger.no_bot", bot_id=str(bot_id), kind=log_kind)
        return False
    try:
        from app.services.max_factory import make_max_bot
        token = decrypt(bot_row.token_encrypted)
        mb = make_max_bot(token)
        try:
            await mb.send_message(chat_id=chat_id_ext, text=text)
            log.info("bot_messenger.sent", chat_id=chat_id_ext, kind=log_kind)
            return True
        finally:
            try:
                await mb.close_session()
            except Exception:
                pass
    except Exception as exc:
        log.warning(
            "bot_messenger.failed",
            chat_id=chat_id_ext, kind=log_kind, error=str(exc),
        )
        return False
