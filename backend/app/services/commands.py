"""Парсер чат-команд бота (Module 3 — Broadcast и команды управления).

Дисциплина: каждая команда — отдельный @register'нутый handler, который
возвращает либо текст ответа в чат, либо None (молча). Парсер сам делает
авторизационную проверку через `is_admin`.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import structlog

from app.config import settings
from app.db.models.broadcast import BroadcastKind
from app.services.broadcast import BroadcastEditor, BroadcastExecutor, BroadcastService

log = structlog.get_logger()


@dataclass
class CommandContext:
    tenant_id: uuid.UUID
    bot_id: uuid.UUID
    chat_id_external: int
    user_id_external: int
    text_after_command: str
    bot: object  # maxapi.Bot
    broadcast_service: BroadcastService
    executor: BroadcastExecutor
    editor: BroadcastEditor


Handler = Callable[[CommandContext], Awaitable[str | None]]


_COMMAND_RE = re.compile(r"^/(?P<cmd>[a-zA-Z_]+)(?:\s+(?P<rest>.+))?$", re.DOTALL)


class CommandRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, name: str, handler: Handler) -> None:
        self._handlers[name.lower()] = handler

    def parse(self, text: str) -> tuple[str, str] | None:
        if not text or not text.startswith("/"):
            return None
        # Игнорируем многострочный leading whitespace
        m = _COMMAND_RE.match(text.strip())
        if not m:
            return None
        return m.group("cmd").lower(), (m.group("rest") or "").strip()

    async def dispatch(self, command: str, ctx: CommandContext) -> str | None:
        handler = self._handlers.get(command)
        if handler is None:
            return f"❌ Неизвестная команда: /{command}"
        try:
            return await handler(ctx)
        except UserError as exc:
            return f"❌ {exc}"
        except Exception:
            log.exception("commands.handler.unhandled", command=command)
            return "❌ Ошибка выполнения. Подробности в логах."


class UserError(Exception):
    """Бизнес-ошибка, текст которой можно показать пользователю."""


# ─── Handlers ─────────────────────────────────────────────────────────────


async def cmd_list_chats(ctx: CommandContext) -> str:
    chats = await ctx.broadcast_service.list_chats_for_bot(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id
    )
    if not chats:
        return "Нет известных чатов. Добавьте бота в чат, чтобы он появился здесь."
    lines = ["📋 Список чатов:"]
    for _, ext_id, title, chat_type in chats:
        title_str = title or "(без названия)"
        lines.append(f"  • {title_str} [{chat_type}]  id={ext_id}")
    return "\n".join(lines)


async def cmd_list_chatsids(ctx: CommandContext) -> str:
    chats = await ctx.broadcast_service.list_chats_for_bot(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id
    )
    if not chats:
        return "—"
    return "\n".join(str(c[1]) for c in chats)


async def cmd_send_now(ctx: CommandContext) -> str:
    # Формат: /send_now [chat_id] [текст]
    if not ctx.text_after_command:
        raise UserError("Формат: /send_now [chat_id] [текст]")
    parts = ctx.text_after_command.split(maxsplit=1)
    if len(parts) < 2:
        raise UserError("Формат: /send_now [chat_id] [текст]")
    try:
        target_ext_id = int(parts[0])
    except ValueError:
        raise UserError(f"chat_id должен быть числом, получено: {parts[0]!r}")
    body = parts[1].strip()
    if not body:
        raise UserError("Текст сообщения пустой.")

    chat_uuid = await ctx.broadcast_service.chat_by_external_id(
        bot_id=ctx.bot_id, external_chat_id=target_ext_id
    )
    if chat_uuid is None:
        raise UserError(
            f"Чат с id={target_ext_id} не найден среди известных боту. "
            f"Сделайте /list_chats чтобы увидеть доступные."
        )

    bc = await ctx.broadcast_service.create_and_queue(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id,
        author_external_id=ctx.user_id_external,
        kind=BroadcastKind.single_chat,
        target_chat_uuids=[chat_uuid],
        text=body,
    )
    summary = await ctx.executor.execute(bc.id)
    short = str(bc.id).split("-")[0]
    if summary.failed == 0:
        return f"✅ Отправлено в чат {target_ext_id}. id рассылки: `{short}`"
    return f"⚠️ Ошибка отправки. id рассылки: `{short}`"


async def cmd_broadcast(ctx: CommandContext) -> str:
    # Формат: /broadcast [текст]
    body = ctx.text_after_command.strip()
    if not body:
        raise UserError("Формат: /broadcast [текст]")
    chats = await ctx.broadcast_service.list_chats_for_bot(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id, broadcastable_only=True
    )
    if not chats:
        raise UserError("Нет чатов для рассылки.")
    target_uuids = [c[0] for c in chats]
    bc = await ctx.broadcast_service.create_and_queue(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id,
        author_external_id=ctx.user_id_external,
        kind=BroadcastKind.all_chats,
        target_chat_uuids=target_uuids,
        text=body,
    )
    summary = await ctx.executor.execute(bc.id)
    short = str(bc.id).split("-")[0]
    return (
        f"📢 Рассылка `{short}`: всего {summary.targets_total}, "
        f"доставлено {summary.delivered}, ошибок {summary.failed}."
    )


# ─── Scheduled ────────────────────────────────────────────────────────────

_DATE_TIME_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})")


def _parse_schedule_datetime(raw: str) -> datetime:
    """Парсит 'ДД.ММ.ГГГГ ЧЧ:ММ' в таймзоне тенанта → UTC."""
    m = _DATE_TIME_RE.match(raw)
    if not m:
        raise UserError("Время в формате ДД.ММ.ГГГГ ЧЧ:ММ (например 31.05.2026 18:00)")
    date_s, time_s = m.group(1), m.group(2)
    try:
        day, month, year = (int(x) for x in date_s.split("."))
        hh, mm = (int(x) for x in time_s.split(":"))
        local = datetime(year, month, day, hh, mm)
    except ValueError:
        raise UserError(f"Неверная дата/время: {raw!r}")
    tz = ZoneInfo(settings.emergency_timezone)
    local_aware = local.replace(tzinfo=tz)
    return local_aware.astimezone(timezone.utc)


async def cmd_schedule(ctx: CommandContext) -> str:
    # Формат: /schedule [chat_id] [ДД.ММ.ГГГГ ЧЧ:ММ] [текст]
    if not ctx.text_after_command:
        raise UserError("Формат: /schedule [chat_id] [ДД.ММ.ГГГГ ЧЧ:ММ] [текст]")
    parts = ctx.text_after_command.split(maxsplit=3)
    if len(parts) < 4:
        raise UserError("Формат: /schedule [chat_id] [ДД.ММ.ГГГГ ЧЧ:ММ] [текст]")
    try:
        target_ext_id = int(parts[0])
    except ValueError:
        raise UserError(f"chat_id должен быть числом, получено: {parts[0]!r}")
    when_utc = _parse_schedule_datetime(f"{parts[1]} {parts[2]}")
    if when_utc <= datetime.now(tz=timezone.utc):
        raise UserError("Время отправки уже прошло.")
    body = parts[3].strip()
    if not body:
        raise UserError("Текст пустой.")

    chat_uuid = await ctx.broadcast_service.chat_by_external_id(
        bot_id=ctx.bot_id, external_chat_id=target_ext_id
    )
    if chat_uuid is None:
        raise UserError(f"Чат id={target_ext_id} не найден.")

    bc = await ctx.broadcast_service.schedule(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id,
        author_external_id=ctx.user_id_external,
        kind=BroadcastKind.single_chat,
        target_chat_uuids=[chat_uuid],
        text=body,
        scheduled_at_utc=when_utc,
    )
    short = str(bc.id).split("-")[0]
    return f"⏰ Запланировано на {parts[1]} {parts[2]}. id: `{short}`"


async def cmd_broadcast_schedule(ctx: CommandContext) -> str:
    # Формат: /broadcast_schedule [ДД.ММ.ГГГГ ЧЧ:ММ] [текст]
    if not ctx.text_after_command:
        raise UserError("Формат: /broadcast_schedule [ДД.ММ.ГГГГ ЧЧ:ММ] [текст]")
    parts = ctx.text_after_command.split(maxsplit=2)
    if len(parts) < 3:
        raise UserError("Формат: /broadcast_schedule [ДД.ММ.ГГГГ ЧЧ:ММ] [текст]")
    when_utc = _parse_schedule_datetime(f"{parts[0]} {parts[1]}")
    if when_utc <= datetime.now(tz=timezone.utc):
        raise UserError("Время отправки уже прошло.")
    body = parts[2].strip()
    if not body:
        raise UserError("Текст пустой.")

    chats = await ctx.broadcast_service.list_chats_for_bot(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id, broadcastable_only=True
    )
    if not chats:
        raise UserError("Нет чатов для рассылки.")
    target_uuids = [c[0] for c in chats]

    bc = await ctx.broadcast_service.schedule(
        tenant_id=ctx.tenant_id, bot_id=ctx.bot_id,
        author_external_id=ctx.user_id_external,
        kind=BroadcastKind.all_chats,
        target_chat_uuids=target_uuids,
        text=body,
        scheduled_at_utc=when_utc,
    )
    short = str(bc.id).split("-")[0]
    return (
        f"⏰ Массовая рассылка запланирована на {parts[0]} {parts[1]} в "
        f"{len(target_uuids)} чат(ов). id: `{short}`"
    )


async def cmd_list_scheduled(ctx: CommandContext) -> str:
    rows = await ctx.broadcast_service.list_scheduled(tenant_id=ctx.tenant_id)
    if not rows:
        return "📭 Нет запланированных рассылок."
    tz = ZoneInfo(settings.emergency_timezone)
    lines = ["⏰ Запланированные рассылки:"]
    for r in rows:
        short = str(r.id).split("-")[0]
        when_local = r.scheduled_at.astimezone(tz).strftime("%d.%m.%Y %H:%M")
        targets = len(r.target_chat_ids or [])
        lines.append(
            f"  • `{short}`  {when_local}  ({r.kind.value}, {targets} чатов)"
        )
    return "\n".join(lines)


async def cmd_cancel(ctx: CommandContext) -> str:
    if not ctx.text_after_command:
        raise UserError("Формат: /cancel [id_рассылки]")
    bc = await ctx.broadcast_service.find_by_short_id(
        tenant_id=ctx.tenant_id, short_id=ctx.text_after_command.strip()
    )
    if bc is None:
        raise UserError(f"Рассылка с префиксом `{ctx.text_after_command}` не найдена.")
    ok = await ctx.broadcast_service.cancel(bc.id)
    short = str(bc.id).split("-")[0]
    if ok:
        return f"❎ Рассылка `{short}` отменена."
    return f"❌ Рассылка `{short}` не в состоянии queued — отменить нельзя."


# ─── Edit / Delete ────────────────────────────────────────────────────────


async def cmd_edit_message(ctx: CommandContext) -> str:
    # Формат: /edit_message [id] [новый текст]
    if not ctx.text_after_command:
        raise UserError("Формат: /edit_message [id_рассылки] [новый текст]")
    parts = ctx.text_after_command.split(maxsplit=1)
    if len(parts) < 2:
        raise UserError("Формат: /edit_message [id_рассылки] [новый текст]")
    bc = await ctx.broadcast_service.find_by_short_id(
        tenant_id=ctx.tenant_id, short_id=parts[0]
    )
    if bc is None:
        raise UserError(f"Рассылка `{parts[0]}` не найдена.")
    if await ctx.broadcast_service.has_children(bc.id):
        raise UserError(
            "Это fan-out рассылка по нескольким ботам — правьте через "
            "веб-интерфейс (там запускается фоновая задача по всем ботам)."
        )
    try:
        summary = await ctx.editor.edit_text(bc.id, parts[1])
    except ValueError as exc:
        raise UserError(str(exc))
    short = str(bc.id).split("-")[0]
    return f"✏️ Отредактировано. id: `{short}`, обновлено доставок: {summary.delivered}"


async def cmd_del_message(ctx: CommandContext) -> str:
    """/del_message [id_рассылки] — удалить ТЕКУЩУЮ доставку в чате, откуда команда.

    Логика: ищем delivery с external_chat_id = текущий chat и удаляем именно его.
    Если delivery не найдено (рассылка не приходила в этот чат) — пробуем удалить
    единственную доставку (для single_chat-рассылок это и есть «удалить рассылку»).
    """
    if not ctx.text_after_command:
        raise UserError("Формат: /del_message [id_рассылки]")
    short = ctx.text_after_command.strip()
    bc = await ctx.broadcast_service.find_by_short_id(tenant_id=ctx.tenant_id, short_id=short)
    if bc is None:
        raise UserError(f"Рассылка `{short}` не найдена.")
    deliveries = await ctx.broadcast_service.get_deliveries(bc.id)
    # 1) приоритет: доставка в этот же чат
    in_this_chat = [d for d in deliveries if d.external_chat_id == ctx.chat_id_external]
    if in_this_chat:
        ok = await ctx.editor.delete_one_delivery(in_this_chat[0].id)
        return "🗑 Удалено в этом чате." if ok else "❌ Не удалось удалить."
    # 2) fallback: одна доставка вообще
    if len(deliveries) == 1:
        ok = await ctx.editor.delete_one_delivery(deliveries[0].id)
        return "🗑 Удалено." if ok else "❌ Не удалось удалить."
    return "ℹ️ Рассылка отправлена в несколько чатов, в этот не приходила. Используйте /del_bc_message."


async def cmd_del_bc_message(ctx: CommandContext) -> str:
    if not ctx.text_after_command:
        raise UserError("Формат: /del_bc_message [id_рассылки]")
    short = ctx.text_after_command.strip()
    bc = await ctx.broadcast_service.find_by_short_id(tenant_id=ctx.tenant_id, short_id=short)
    if bc is None:
        raise UserError(f"Рассылка `{short}` не найдена.")
    if await ctx.broadcast_service.has_children(bc.id):
        raise UserError(
            "Это fan-out рассылка по нескольким ботам — отзывайте через "
            "веб-интерфейс (там запускается фоновая задача по всем ботам)."
        )
    summary = await ctx.editor.delete_all(bc.id)
    return (
        f"🗑 Удалено во всех чатах. id: `{str(bc.id).split('-')[0]}`, "
        f"всего {summary.targets_total} доставок."
    )


def build_default_registry() -> CommandRegistry:
    r = CommandRegistry()
    r.register("list_chats", cmd_list_chats)
    r.register("list_chatsids", cmd_list_chatsids)
    r.register("send_now", cmd_send_now)
    r.register("broadcast", cmd_broadcast)
    r.register("schedule", cmd_schedule)
    r.register("broadcast_schedule", cmd_broadcast_schedule)
    r.register("list_scheduled", cmd_list_scheduled)
    r.register("cancel", cmd_cancel)
    r.register("edit_message", cmd_edit_message)
    r.register("del_message", cmd_del_message)
    r.register("del_bc_message", cmd_del_bc_message)
    return r
