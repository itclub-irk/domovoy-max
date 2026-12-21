"""Адаптер MAX (long-polling) с БД-источником данных.

Жизненный цикл события `message.received`:
1. resolve route → (tenant, bot, chat) из БД (auto-discovery новых чатов).
2. soft-mute pre-check: Redis-ключ `mute:{ext_chat_id}:{ext_user_id}`, при
   промахе (ключи потеряны) — проверка `MuteState` по БД с прогревом ключа.
3. Публичные команды по @mention: «проверь» (self-check), «помощь» / «инфо»
   — работают даже в чатах со status='pending', чтобы пользователи могли
   убедиться, что бот добавлен и понять, что делать дальше.
4. Если `chat.status != 'active'` — выходим (модерация/emergency/admin commands
   не работают до одобрения чата администратором УК через UI).
5. Фишинг: URL/домены в тексте → матч по активным паттернам тенанта → delete +
   warn, `Violation(kind=phishing)` (whitelist — только лог, без санкций).
6. Админские команды (`/broadcast` etc.) — только от пользователей из
   `ADMIN_EXTERNAL_USER_IDS`.
7. Модерация: мат → delete + warn, `Violation` и `MuteState`, шкала санкций.
8. Emergency: триггер → ответ-шаблон, `TriggerLog`, cooldown в Redis.
9. Иначе — молча игнорируем (echo отключено).

Старые `MODERATION_CHAT_ID` / `EMERGENCY_CHAT_ID` из `.env` оставлены как
опциональный allowlist (если задан — модуль работает ТОЛЬКО в этом чате
поверх gating-логики). По умолчанию пусто — модули работают во всех
`status='active'` чатах тенанта.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from redis.asyncio import Redis
from sqlalchemy import select

from maxapi import Bot, Dispatcher

from app.config import settings
from app.db.models.ai import AiLog
from app.db.models.core import Bot as BotModel, Tenant
from app.db.models.moderation import MuteState
from app.db.session import AsyncSessionLocal
from app.services.ai_service import answer_for_tenant, get_context as ai_get_context
from app.services.audit_service import write_audit_autocommit
from app.services.broadcast import BroadcastEditor, BroadcastExecutor, BroadcastService
from app.services.commands import CommandContext, build_default_registry
from app.services.emergency_db import DbEmergencyService
from app.services.log_redact import (
    redact_name,
    redact_text,
    sanitize_event_payload,
)
from app.services.max_factory import make_max_bot
from app.services.max_patches import apply_max_patches
from app.bot_defaults import CAPABILITY_LINES, DEFAULT_HELP_TEMPLATE, render_text
from app.services.moderation_db import (
    DbModerationService,
    apply_redis_mute,
)
from app.services.moderation_exempt import is_exempt
from app.services.mute_semantics import active_mute_clause
from app.services.phishing_db import DbPhishingService
from app.services.routing import RouteResolver
from app.services.scheduler import BroadcastScheduler
from app.services.unblock_service import create_unblock_request, is_unblock_trigger

log = structlog.get_logger()

# Патч maxapi: bot_added/bot_removed без объекта user с 10.12.2026
apply_max_patches()


# Триггерные фразы для команд по @mention (case-insensitive, без пунктуации)
_CHECK_PHRASES = ("проверь", "проверка", "ты живой", "работаешь", "check", "/check", "статус")
_INFO_PHRASES = ("помощь", "помоги", "инфо", "info", "help", "/help", "/info")

# ИИ-помощник: rate-limit. Сейчас захардкожено, в перспективе вынести в
# tenant.settings (как для unblock-лимита, ToDo в плане).
# Текущие значения — для пилотной фазы (тестирование + первые реальные УК).
# На «зрелом» проде стоит снизить (10/100) и крутить через UI организации.
_AI_MIN_TEXT_LEN = 3
_AI_USER_LIMIT_PER_HOUR = 100
_AI_TENANT_LIMIT_PER_HOUR = 1000
_AI_RATE_LIMIT_WINDOW_SEC = 3600

# Дружелюбные отказы при превышении лимита или отключённом ИИ.
_AI_RATE_LIMIT_REPLY = (
    "Слишком много запросов подряд. Попробуйте позже — лимит обновится в течение часа."
)

# Negative-кэш soft-mute: «в БД действующего мута нет». Держим коротко —
# мут, поставленный в обход Redis (или после потери ключей), должен начать
# применяться в пределах минуты.
_MUTE_NEGATIVE_TTL = 60

# Период подсчёта → как сказать жильцу
_PERIOD_LABELS = {
    "lifetime": "за всё время",
    "month": "за календарный месяц",
    "week": "за неделю",
}


def _format_duration_minutes(dur: int | None) -> str:
    """«60 → 1 ч.», «720 → 12 ч.», «45 → 45 мин.», None → 'бессрочно'."""
    if dur is None:
        return "бессрочно"
    if dur >= 60 and dur % 60 == 0:
        hrs = dur // 60
        return f"{hrs} ч." if hrs > 1 else "1 ч."
    if dur >= 60:
        return f"{dur} мин. (≈{dur // 60} ч.)"
    return f"{dur} мин."


def _format_mute_scale_rules(mute_scale: dict | None) -> list[str]:
    """Развернуть mute_scale в список «1-е нарушение — предупреждение, ...»"""
    if not mute_scale:
        return []
    try:
        keys = sorted(mute_scale.keys(), key=lambda k: int(k))
    except (TypeError, ValueError):
        return []
    lines: list[str] = []
    for k in keys:
        rule = mute_scale.get(k) or {}
        action = rule.get("action")
        if action == "warn":
            lines.append(f"  {k}-е нарушение — предупреждение")
        elif action == "mute":
            dur = _format_duration_minutes(rule.get("duration_minutes"))
            lines.append(f"  {k}-е нарушение — блокировка {dur}")
        elif action == "ban":
            lines.append(f"  {k}-е нарушение — исключение из чата (бан)")
        elif action:
            lines.append(f"  {k}-е нарушение — {action}")
    return lines


def _next_rule_preview(mute_scale: dict | None, current_level: int | None) -> str | None:
    """«Следующее нарушение → блокировка 12 ч.» по mute_scale и текущему уровню."""
    if not mute_scale or current_level is None:
        return None
    next_key = str(current_level + 1)
    rule = mute_scale.get(next_key)
    if not rule:
        # Текущий уже последний — эскалации нет. Считается, что worst-case рулит.
        return None
    action = rule.get("action")
    if action == "warn":
        return "Следующее нарушение → ещё одно предупреждение."
    if action == "mute":
        dur = _format_duration_minutes(rule.get("duration_minutes"))
        # `_format_duration_minutes` уже даёт точку («1 ч.»), либо «бессрочно» без точки
        if dur.endswith("."):
            return f"Следующее нарушение → блокировка {dur}"
        return f"Следующее нарушение → блокировка {dur}."
    if action == "ban":
        return "Следующее нарушение → исключение из чата (бан)."
    return None


def _parse_admin_ids(csv_value: str) -> set[int]:
    if not csv_value:
        return set()
    out: set[int] = set()
    for piece in csv_value.split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            out.add(int(piece))
        except ValueError:
            log.warning("admin_allowlist.bad_id", value=piece)
    return out


def _safe_dump(obj: Any) -> dict:
    """Безопасный dump pydantic-объекта в dict для логирования."""
    if obj is None:
        return {}
    for attr in ("model_dump", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                data = fn()
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
    try:
        return dict(obj)
    except Exception:
        return {"_repr": repr(obj)}


class MaxAdapter:
    def __init__(self, token: str, bot_external_id: int | None = None):
        if not token:
            raise ValueError("MaxAdapter token is empty")
        self.bot = make_max_bot(token)
        self.dp = Dispatcher()
        self._bot_external_id = bot_external_id
        self._bot_username: str | None = None
        self._bot_first_name: str | None = None
        self._tz = ZoneInfo(settings.emergency_timezone)

        # Сервисы — создаются заранее, init происходит в run()
        self._redis: Redis | None = None
        self._router: RouteResolver | None = None
        self._moderation = DbModerationService()
        self._phishing = DbPhishingService()
        self._emergency = DbEmergencyService()
        self._broadcast = BroadcastService()
        self._executor = BroadcastExecutor(bot=self.bot, rps=settings.max_api_rps)
        self._editor = BroadcastEditor(bot=self.bot, rps=settings.max_api_rps)
        # Планировщик создаётся в run(): ему нужен bot_id, который известен
        # только после RouteResolver.init().
        self._scheduler: BroadcastScheduler | None = None
        self._commands = build_default_registry()
        self._admin_ext_ids: set[int] = _parse_admin_ids(settings.admin_external_user_ids)
        log.info(
            "admin_allowlist.loaded",
            count=len(self._admin_ext_ids),
            ids=sorted(self._admin_ext_ids),
        )

        try:
            self._redis = Redis.from_url(settings.redis_url, decode_responses=True)
            log.info("redis.initialized", url_scheme=settings.redis_url.split("://")[0])
        except Exception as exc:
            log.exception("redis.init_failed", error=str(exc))

        self._register_handlers()

    # ──────────────────────────────────────────────────────────────────
    # Handlers (MAX dispatcher → routing → modules)
    # ──────────────────────────────────────────────────────────────────

    def _register_handlers(self) -> None:
        @self.dp.message_created()
        async def _on_message(event):  # type: ignore[no-redef]
            log.info("max.event.message_created", payload=sanitize_event_payload(_safe_dump(event)))
            try:
                await self._handle_message_created(event)
            except Exception:
                log.exception("max.handler.unhandled_error")

        @self.dp.message_edited()
        async def _on_message_edited(event):  # type: ignore[no-redef]
            log.info("max.event.message_edited", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.message_removed()
        async def _on_message_removed(event):  # type: ignore[no-redef]
            log.info("max.event.message_removed", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.message_callback()
        async def _on_message_callback(event):  # type: ignore[no-redef]
            log.info("max.event.message_callback", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.bot_added()
        async def _on_bot_added(event):  # type: ignore[no-redef]
            log.info("max.event.bot_added", payload=sanitize_event_payload(_safe_dump(event)))
            try:
                await self._on_bot_added_handler(event)
            except Exception:
                log.exception("bot_added.handler_failed")

        @self.dp.bot_started()
        async def _on_bot_started(event):  # type: ignore[no-redef]
            log.info("max.event.bot_started", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.bot_removed()
        async def _on_bot_removed(event):  # type: ignore[no-redef]
            log.info("max.event.bot_removed", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.bot_stopped()
        async def _on_bot_stopped(event):  # type: ignore[no-redef]
            log.info("max.event.bot_stopped", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.user_added()
        async def _on_user_added(event):  # type: ignore[no-redef]
            log.info("max.event.user_added", payload=sanitize_event_payload(_safe_dump(event)))
            # Auto-discovery: первое событие из чата может прийти именно как
            # user_added (кого-то добавили в чат, где сидит бот). Регистрируем
            # запись Chat, чтобы UK увидела чат в /chats со status='pending'.
            try:
                ch_id = self._extract_chat_id(event)
                if ch_id is not None and self._router is not None:
                    await self._router.resolve(external_chat_id=ch_id, chat_type="chat")
            except Exception:
                log.exception("user_added.auto_discovery_failed")
            # Антискам-детектор массовых добавлений (трек «Служба ЖКХ ИО»).
            # Дефолт — только алерт: инцидент в /joinspam решает оператор.
            try:
                await self._on_user_added_joinspam(event)
            except Exception:
                log.exception("user_added.joinspam_failed")

    async def _on_user_added_joinspam(self, event: Any) -> None:
        from app.services.joinspam import (
            get_tenant_joinspam_settings,
            handle_user_added,
        )

        ch_id = self._extract_chat_id(event)
        if ch_id is None or self._router is None:
            return
        user_obj = getattr(event, "user", None)
        user_id = getattr(user_obj, "user_id", None) if user_obj is not None else None
        if user_id is None:
            # Возможна структура с user_id на верхнем уровне (как bot_added)
            user_id = getattr(event, "user_id", None)
        if user_id is None:
            log.warning("joinspam.no_user_id", chat_id=ch_id)
            return
        user_id = int(user_id)
        if getattr(user_obj, "is_bot", False):
            return
        first = getattr(user_obj, "first_name", "") if user_obj is not None else ""
        last = getattr(user_obj, "last_name", "") if user_obj is not None else ""
        user_name = " ".join(p for p in (first or "", last or "") if p).strip() or None

        # Кто добавлял: inviter_id (документирован в user_added; None —
        # вступление по invite-link). Скам-детектор трекает и приглашающего.
        inviter_id = getattr(event, "inviter_id", None)
        if inviter_id is not None:
            inviter_id = int(inviter_id)

        chat_obj = getattr(event, "chat", None)
        title = getattr(chat_obj, "title", None) if chat_obj is not None else None

        async with AsyncSessionLocal() as s:
            tenant_settings = await get_tenant_joinspam_settings(s, self._router.tenant_id)
        outcome = await handle_user_added(
            self._redis,
            tenant_id=self._router.tenant_id,
            tenant_settings=tenant_settings,
            external_chat_id=int(ch_id),
            chat_title=title,
            user_id=user_id,
            user_name=user_name,
            inviter_id=inviter_id,
            max_bot=self.bot,
        )
        log.info("joinspam.user_added_outcome", chat_id=ch_id, user_id=user_id,
                 inviter_id=inviter_id, **outcome)

        @self.dp.user_removed()
        async def _on_user_removed(event):  # type: ignore[no-redef]
            log.info("max.event.user_removed", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.message_chat_created()
        async def _on_message_chat_created(event):  # type: ignore[no-redef]
            log.info("max.event.message_chat_created", payload=sanitize_event_payload(_safe_dump(event)))

        @self.dp.chat_title_changed()
        async def _on_chat_title_changed(event):  # type: ignore[no-redef]
            log.info("max.event.chat_title_changed", payload=sanitize_event_payload(_safe_dump(event)))
            try:
                await self._on_chat_title_changed_handler(event)
            except Exception:
                log.exception("chat_title_changed.handler_failed")

    # ──────────────────────────────────────────────────────────────────
    # Core message handler
    # ──────────────────────────────────────────────────────────────────

    async def _handle_message_created(self, event: Any) -> None:
        chat_id_ext = self._extract_chat_id(event)
        user_id = self._extract_sender_id(event)
        chat_type = self._extract_chat_type(event)
        text = self._extract_text(event) or ""

        if chat_id_ext is None or self._router is None:
            log.warning("max.skip.no_chat_or_router", chat_id=chat_id_ext)
            return

        # ── Auto-discovery: создаём Chat в БД ДО любых других проверок ──
        # Раньше resolve() стоял после soft-mute, и если бот был добавлен
        # в чат до того, как его токен подцепили в платформе (т.е. событие
        # bot_added потеряно) — чат никогда не попадал в /chats. Теперь
        # любое сообщение от unknown chat сразу регистрирует его как
        # pending (для group) или active (для dialog).
        try:
            route = await self._router.resolve(
                external_chat_id=chat_id_ext, chat_type=chat_type
            )
        except Exception:
            log.exception("routing.resolve_failed", chat_id=chat_id_ext)
            return

        # ── Боты не модерируются ───────────────────────────────────────
        # Самый ранний выход: ни профан, ни фишинг, ни emergency, ни
        # админ-команды к сообщениям ботов не применяются.
        if self._sender_is_bot(event):
            log.debug(
                "moderation.skip_bot",
                chat_id=chat_id_ext, user_id=user_id,
                bot_external_id=self._bot_external_id,
            )
            return

        # ── Soft-mute pre-check ─────────────────────────────────────────
        if (
            self._redis is not None
            and user_id is not None
            and await self._is_user_muted(route, chat_id_ext, user_id)
        ):
            mid = self._extract_mid(event)
            log.info(
                "mute.soft_delete",
                chat_id=chat_id_ext, user_id=user_id, mid=mid,
            )
            try:
                await event.message.delete()
            except Exception as exc:
                log.warning("mute.delete_failed", error=str(exc))
            return

        # ── Заявка жителя на вступление в чат дома (ЛС бота) ──────────
        # Трек «Служба ЖКХ ИО»: FSM (ФИО → основание → адрес) → JoinRequest
        # оператору в веб-консоль. Проверяем до unblock-триггера: если идёт
        # диалог заявки, следующие сообщения — её ввод, а не команды.
        if (
            route.chat_type == "dialog"
            and user_id is not None
            and text
        ):
            try:
                from app.services import join_requests
                sender_name = self._extract_sender_name(event)
                reply = await join_requests.handle_dm(
                    self._redis,
                    tenant_id=route.tenant_id,
                    bot_id=route.bot_id,
                    external_user_id=user_id,
                    external_chat_id_dm=route.external_chat_id,
                    account_name=sender_name if sender_name != "пользователь" else None,
                    text=text,
                )
                if reply is not None:
                    await self.bot.send_message(chat_id=route.external_chat_id, text=reply)
                    return
            except Exception:
                log.exception("joinreq.dm_handler_failed")

        # ── Запрос разблокировки в ЛС бота ─────────────────────────────
        # Только в личных диалогах: фразы «разблок», «unmute», «сними мут»
        # создают `UnblockRequest`. Админ УК принимает решение через UI.
        if (
            route.chat_type == "dialog"
            and user_id is not None
            and is_unblock_trigger(text)
        ):
            sender_name = self._extract_sender_name(event)
            sender_username = self._extract_sender_username(event)
            try:
                result = await create_unblock_request(
                    tenant_id=route.tenant_id,
                    external_user_id=user_id,
                    external_chat_id_dm=route.external_chat_id,
                    requester_name=sender_name if sender_name != "пользователь" else None,
                    requester_username=sender_username,
                    message_text=(text or "")[:500] or None,
                )
                await self.bot.send_message(chat_id=route.external_chat_id, text=result.reply_text)
                log.info(
                    "unblock.dm_replied",
                    chat_id=route.external_chat_id,
                    user_id=user_id,
                    created=len(result.created_ids),
                )
            except Exception:
                log.exception("unblock.dm_handler_failed")
            return

        # ── Публичные команды по @mention (работают даже в pending) ────
        # @mention — единственный способ для пользователя позвать бота
        # на проверку: текст без @ игнорируется, чтобы бот не «шумел».
        if self._is_mention_to_me(event, text):
            phrase = self._extract_mention_phrase(text)
            log.info(
                "mention.received",
                chat_id=chat_id_ext, user_id=user_id,
                phrase=redact_text(phrase), status=route.status,
            )
            if phrase in _CHECK_PHRASES or any(p in phrase for p in _CHECK_PHRASES):
                await self._handle_check_command(route)
                return
            if phrase in _INFO_PHRASES or any(p in phrase for p in _INFO_PHRASES):
                await self._handle_info_command(route)
                return
            # @mention со свободным вопросом → если ИИ включён и чат активен,
            # пробуем ответить через справочник. Иначе — обычная подсказка про команды.
            if (
                route.status == "active"
                and user_id is not None
                and phrase
                and await self._maybe_ai_reply(phrase, route, user_id, source="mention")
            ):
                return
            await self._reply_unknown_mention(route)
            return

        # ── Gate: чат должен быть одобрен ──────────────────────────────
        if route.status != "active":
            log.info(
                "max.skip.chat_not_active",
                chat_id=chat_id_ext, status=route.status,
            )
            return

        # ── Команды бота (только админы из ADMIN_EXTERNAL_USER_IDS) ────
        if (
            user_id is not None
            and text
            and text.startswith("/")
            and user_id in self._admin_ext_ids
        ):
            handled = await self._try_command(event, text, route, user_id)
            if handled:
                return

        # ── Освобождение от модерации: операторы и админы чатов ──────────
        # После админ-команд (команды обрабатываются всегда) и до фишинга/
        # модерации/emergency. Пишем только debug, в audit — не пишем.
        exempt_reason = await is_exempt(
            tenant_id=route.tenant_id,
            chat=route,
            sender_external_id=user_id,
            redis=self._redis,
            bot=self.bot,
            admin_ids=self._admin_ext_ids,
        )
        if exempt_reason is not None:
            log.debug(
                "moderation.exempt",
                chat_id=chat_id_ext, user_id=user_id, reason=exempt_reason,
            )
            return

        # ── Фишинг: URL/домены → delete + warn ─────────────────────────
        # После админ-команд: ссылка в тексте команды (например /broadcast
        # с URL) не должна удаляться как фишинг.
        if await self._maybe_phish(event, text, route, user_id):
            return

        # ── Модерация ──────────────────────────────────────────────────
        if await self._maybe_moderate(event, text, route, user_id):
            return

        # ── Emergency ──────────────────────────────────────────────────
        if await self._maybe_emergency(event, text, route, user_id):
            return

        # ── ИИ-помощник в ЛС ───────────────────────────────────────────
        # Срабатывает последним: если не unblock-trigger, не команда, не мат,
        # не emergency-триггер — даём LLM шанс ответить по справочнику тенанта.
        # ai_enabled читается из tenants.settings.ai.enabled (кэш 60с).
        if route.chat_type == "dialog" and user_id is not None and text:
            await self._maybe_ai_reply(text, route, user_id, source="dm")
            return

    # ──────────────────────────────────────────────────────────────────
    # bot_added → register chat, save title, send welcome
    # ──────────────────────────────────────────────────────────────────

    async def _on_bot_added_handler(self, event: Any) -> None:
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None or self._router is None:
            return
        chat_id_int = int(chat_id)

        # Извлекаем title из события (если есть)
        chat_obj = getattr(event, "chat", None)
        title = getattr(chat_obj, "title", None) if chat_obj is not None else None

        # Если title не пришёл в событии — спросим MAX SDK
        if not title:
            try:
                chat_info = await self.bot.get_chat_by_id(chat_id_int)
                title = getattr(chat_info, "title", None)
            except Exception as exc:
                log.warning("auto_register.title_fetch_failed", chat_id=chat_id_int, error=str(exc))

        # Тип чата — `bot_added` для группы (это и есть формат события)
        chat_type_hint = "chat"

        route = await self._router.resolve(
            external_chat_id=chat_id_int,
            chat_type=chat_type_hint,
            title=title,
        )

        # Отправляем приветствие (даже если чат уже существовал — например, повторное добавление после kick)
        await self._send_welcome(chat_id_int, route)

        # Сохраняем права бота в чате (запросом get_me_from_chat). Это важно
        # для алерта «N чатов без прав модератора у бота» на дашборде УК.
        try:
            is_admin = await self._check_bot_is_admin(chat_id_int)
            await self._save_bot_rights(chat_id_int, is_admin)
        except Exception:
            log.exception("bot_added.rights_check_failed", chat_id=chat_id_int)

    async def _on_chat_title_changed_handler(self, event: Any) -> None:
        chat_id = getattr(event, "chat_id", None)
        title = getattr(event, "title", None)
        if chat_id is None or title is None or self._router is None:
            return
        await self._router.update_title(external_chat_id=int(chat_id), title=title)

    # ──────────────────────────────────────────────────────────────────
    # Welcome / Info / Check
    # ──────────────────────────────────────────────────────────────────

    async def _get_bot_row(self) -> BotModel | None:
        """Строка своего бота (у адаптера один бот) — для полей личности.
        Без кэша: личность меняется через UI редко, но приветствие/помощь —
        события нечастые, так что свежесть важнее экономии одного запроса."""
        bot_id = getattr(self._router, "bot_id", None) if self._router else None
        if bot_id is None:
            return None
        async with AsyncSessionLocal() as s:
            return (
                await s.execute(select(BotModel).where(BotModel.id == bot_id))
            ).scalar_one_or_none()

    async def _get_tenant_name(self, tenant_id: uuid.UUID) -> str:
        """Имя УК, которое видит житель. Если у бота задан свой display_name
        (второе юрлицо кабинета) — представляемся им, иначе именем тенанта."""
        bot = await self._get_bot_row()
        bot_name = (getattr(bot, "display_name", None) or "").strip()
        if bot_name:
            return bot_name
        async with AsyncSessionLocal() as s:
            tenant = (
                await s.execute(select(Tenant).where(Tenant.id == tenant_id))
            ).scalar_one_or_none()
        return (tenant.name if tenant else None) or "ваша УК"

    def _bot_mention_handle(self) -> str:
        return f"@{self._bot_username}" if self._bot_username else "@бота"

    async def _get_tenant_welcome_intro(self, tenant_id: uuid.UUID) -> str | None:
        """Кастомный intro-блок приветствия из tenants.welcome_intro.

        Без кэширования: меняется редко через UI, обновление должно быть видно
        сразу в следующем bot_added без рестарта web.

        Приоритет — своё приветствие бота, потом кабинета (второе юрлицо может
        приветствовать по-своему).
        """
        try:
            bot = await self._get_bot_row()
            bot_intro = (getattr(bot, "welcome_intro", None) or "").strip()
            if bot_intro:
                return bot_intro
            async with AsyncSessionLocal() as s:
                tenant = (
                    await s.execute(select(Tenant).where(Tenant.id == tenant_id))
                ).scalar_one_or_none()
            if tenant is None:
                return None
            raw = (getattr(tenant, "welcome_intro", None) or "").strip()
            return raw or None
        except Exception:
            log.exception("welcome.intro_fetch_failed", tenant_id=str(tenant_id))
            return None

    async def _send_welcome(self, chat_id_ext: int, route) -> None:
        tenant_name = await self._get_tenant_name(route.tenant_id)
        bot_handle = self._bot_mention_handle()

        # Intro: кастомный из tenants.welcome_intro или дефолт. Плейсхолдеры
        # {tenant_name} и {bot_handle} подставляем простым replace.
        intro = await self._get_tenant_welcome_intro(route.tenant_id)
        if intro:
            intro_rendered = (
                intro.replace("{tenant_name}", tenant_name)
                     .replace("{bot_handle}", bot_handle)
            )
            intro_lines = intro_rendered.splitlines() or [intro_rendered]
        else:
            intro_lines = [f"👋 Здравствуйте! Я бот «Домовой Макс» от УК {tenant_name}."]

        lines = list(intro_lines) + [
            "",
            "Что я умею:",
            *CAPABILITY_LINES,
        ]

        # Блок «Правила и санкции» — читаем mute_scale тенанта
        mod_cache = await self._moderation.ensure_loaded(route.tenant_id)
        policy = mod_cache.policy
        if policy and policy.active and getattr(policy, "mute_scale", None):
            rules = _format_mute_scale_rules(policy.mute_scale)
            if rules:
                period_label = _PERIOD_LABELS.get(str(getattr(policy, "period", "month")), "")
                period_part = f" (счёт нарушений {period_label})" if period_label else ""
                lines += ["", f"Правила{period_part}:"] + rules

        if route.status == "pending":
            lines += [
                "",
                "⏳ Чат добавлен на согласование к администратору УК.",
                "   До одобрения я ничего не делаю в этом чате.",
            ]
        lines += [
            "",
            "Чтобы я мог удалять сообщения, мне понадобятся права",
            "«Удалять сообщения» и «Управление участниками» в настройках чата.",
            "",
            f"Проверить, что я работаю: написать «{bot_handle} проверь».",
            f"Список возможностей: «{bot_handle} помощь».",
            "",
            "Если получили блокировку несправедливо — напишите мне в личку: «разблок».",
        ]
        text = "\n".join(lines)
        try:
            await self.bot.send_message(chat_id=chat_id_ext, text=text)
            log.info("welcome.sent", chat_id=chat_id_ext, status=route.status)
        except Exception as exc:
            log.warning("welcome.send_failed", chat_id=chat_id_ext, error=str(exc))

    async def _check_bot_is_admin(self, chat_id_ext: int) -> bool:
        """Проверка прав бота в чате через `get_me_from_chat`.

        Возвращает True, если получилось определить роль и она — администратор.
        В случае ошибки SDK или неопределённой схемы — возвращает False
        и пишет warning.
        """
        try:
            me = await self.bot.get_me_from_chat(chat_id=chat_id_ext)
        except Exception as exc:
            log.warning("selfcheck.get_me_from_chat_failed", chat_id=chat_id_ext, error=str(exc))
            return False
        # Возможные формы: .role / .permission / .is_admin / .is_owner
        for attr in ("role", "permission", "permissions", "status"):
            val = getattr(me, attr, None)
            if val is None:
                continue
            s = str(val).lower()
            if "admin" in s or "owner" in s:
                return True
        for attr in ("is_admin", "is_owner"):
            val = getattr(me, attr, None)
            if val is True:
                return True
        return False

    async def _save_bot_rights(self, external_chat_id: int, is_admin: bool) -> None:
        """Сохранить результат проверки прав в Chat. Не падает на ошибках БД."""
        if self._router is None:
            return
        try:
            from datetime import datetime, timezone
            from sqlalchemy import update
            from app.db.models.core import Chat
            from app.db.session import AsyncSessionLocal
            async with AsyncSessionLocal() as s:
                async with s.begin():
                    await s.execute(
                        update(Chat).where(
                            Chat.bot_id == self._router.bot_id,
                            Chat.external_chat_id == external_chat_id,
                        ).values(
                            bot_has_admin_rights=is_admin,
                            bot_rights_checked_at=datetime.now(tz=timezone.utc),
                        )
                    )
        except Exception:
            log.exception("bot_rights.save_failed", chat_id=external_chat_id)

    async def _handle_check_command(self, route) -> None:
        is_admin = await self._check_bot_is_admin(route.external_chat_id)
        await self._save_bot_rights(route.external_chat_id, is_admin)

        mod_cache = await self._moderation.ensure_loaded(route.tenant_id)
        emer_cache = await self._emergency.ensure_loaded(route.tenant_id)

        status_label = {
            "active": "активен",
            "pending": "ожидает одобрения УК",
            "disabled": "отключён",
        }.get(route.status, route.status)

        mod_active = bool(mod_cache.policy and getattr(mod_cache.policy, "active", False))
        mod_words = len(getattr(mod_cache, "words", []) or [])
        emer_topics = len(getattr(emer_cache, "topics", []) or [])
        # Именно contacts_for(bot): у бота могут быть свои контакты поверх общих.
        emer_contacts = len(emer_cache.contacts_for(route.bot_id))

        lines = [
            "✅ Я работаю.",
            "",
            f"• Статус чата: {status_label}",
            f"• Я администратор чата: {'ДА' if is_admin else 'НЕТ'}",
            f"• Модерация мата: {'ВКЛ' if mod_active else 'ВЫКЛ'} ({mod_words} слов в словаре)",
            f"• АДС / аварийные: {'ВКЛ' if emer_topics else 'ВЫКЛ'} ({emer_topics} тем, {emer_contacts} контактов)",
        ]
        if not is_admin:
            lines += [
                "",
                "⚠️ Без прав администратора я не смогу удалять сообщения.",
                "   Передайте мне роль администратора в настройках чата.",
            ]
        if route.status == "pending":
            lines += [
                "",
                "⏳ Чат ждёт одобрения администратором УК.",
                "   До одобрения модерация и АДС в этом чате не работают.",
            ]
        try:
            await self.bot.send_message(chat_id=route.external_chat_id, text="\n".join(lines))
            log.info("selfcheck.sent", chat_id=route.external_chat_id, is_admin=is_admin, status=route.status)
        except Exception as exc:
            log.exception("selfcheck.send_failed", error=str(exc))

    async def _get_tenant_help_text(self, tenant_id: uuid.UUID) -> str | None:
        """Кастомный текст помощи из tenants.help_text (без кэша, как welcome_intro).

        Меняется редко через UI; должно подхватываться сразу, без рестарта web.

        Приоритет — свой текст помощи бота, потом кабинета.
        """
        try:
            bot = await self._get_bot_row()
            bot_help = (getattr(bot, "help_text", None) or "").strip()
            if bot_help:
                return bot_help
            async with AsyncSessionLocal() as s:
                tenant = (
                    await s.execute(select(Tenant).where(Tenant.id == tenant_id))
                ).scalar_one_or_none()
            if tenant is None:
                return None
            raw = (getattr(tenant, "help_text", None) or "").strip()
            return raw or None
        except Exception:
            log.exception("help.text_fetch_failed", tenant_id=str(tenant_id))
            return None

    async def _handle_info_command(self, route) -> None:
        tenant_name = await self._get_tenant_name(route.tenant_id)
        bot_handle = self._bot_mention_handle()
        # Кастомный текст помощи из настроек УК или согласованный с приветствием
        # дефолт. Плейсхолдеры {tenant_name}/{bot_handle} подставляем простым replace.
        template = await self._get_tenant_help_text(route.tenant_id) or DEFAULT_HELP_TEMPLATE
        text = render_text(template, tenant_name, bot_handle)
        try:
            await self.bot.send_message(chat_id=route.external_chat_id, text=text)
            log.info("info.sent", chat_id=route.external_chat_id)
        except Exception as exc:
            log.exception("info.send_failed", error=str(exc))

    async def _reply_unknown_mention(self, route) -> None:
        bot_handle = self._bot_mention_handle()
        text = (
            f"Я не понял команду. Попробуйте: «{bot_handle} проверь» (самопроверка) "
            f"или «{bot_handle} помощь» (что я умею)."
        )
        try:
            await self.bot.send_message(chat_id=route.external_chat_id, text=text)
        except Exception as exc:
            log.warning("mention.unknown_reply_failed", error=str(exc))

    # ──────────────────────────────────────────────────────────────────
    # Mention detection
    # ──────────────────────────────────────────────────────────────────

    def _is_mention_to_me(self, event: Any, text: str) -> bool:
        # 1. Структурированный mention в markup
        body = getattr(getattr(event, "message", None), "body", None)
        markup = getattr(body, "markup", None) if body is not None else None
        if markup:
            for m in markup:
                m_type = (getattr(m, "type", None) or "").lower()
                if m_type not in ("mention", "user_mention"):
                    continue
                # пробуем сравнить по id
                mid = getattr(m, "user_id", None) or getattr(m, "id", None)
                if mid is not None and self._bot_external_id is not None and int(mid) == int(self._bot_external_id):
                    return True
                # по username
                mu = getattr(m, "username", None) or getattr(m, "name", None) or getattr(m, "value", None)
                if (
                    mu
                    and isinstance(mu, str)
                    and self._bot_username
                    and mu.lstrip("@").lower() == self._bot_username.lower()
                ):
                    return True

        # 2. Regex fallback по тексту: @<username>
        if not text or not self._bot_username:
            return False
        pattern = r"(?:^|\s)@" + re.escape(self._bot_username) + r"\b"
        return bool(re.search(pattern, text, re.IGNORECASE))

    def _extract_mention_phrase(self, text: str) -> str:
        """Текст после @bot_username, приведённый к нижнему регистру, без пунктуации.

        Если @-метки нет (markup-mention) — возвращает весь text lowercased.
        """
        if not text:
            return ""
        s = text
        if self._bot_username:
            s = re.sub(
                r"(?:^|\s)@" + re.escape(self._bot_username) + r"\b",
                " ",
                s,
                flags=re.IGNORECASE,
            )
        # стрип пунктуации по краям и lowercase
        s = re.sub(r"[^\w\s/]+", " ", s, flags=re.UNICODE)
        s = re.sub(r"\s+", " ", s).strip().lower()
        return s

    # ──────────────────────────────────────────────────────────────────
    # Module: Commands (Broadcast etc.) — только админы
    # ──────────────────────────────────────────────────────────────────

    async def _try_command(self, event: Any, text: str, route, user_id: int) -> bool:
        parsed = self._commands.parse(text)
        if parsed is None:
            return False
        command, rest = parsed
        ctx = CommandContext(
            tenant_id=route.tenant_id,
            bot_id=route.bot_id,
            chat_id_external=route.external_chat_id,
            user_id_external=user_id,
            text_after_command=rest,
            bot=self.bot,
            broadcast_service=self._broadcast,
            executor=self._executor,
            editor=self._editor,
        )
        log.info(
            "commands.dispatch",
            command=command,
            user_id=user_id,
            chat_id=route.external_chat_id,
        )
        reply = await self._commands.dispatch(command, ctx)
        if reply:
            try:
                await self.bot.send_message(chat_id=route.external_chat_id, text=reply)
            except Exception as exc:
                log.exception("commands.reply_failed", error=str(exc))
        return True

    # ──────────────────────────────────────────────────────────────────
    # Module: Phishing
    # ──────────────────────────────────────────────────────────────────

    async def _maybe_phish(self, event: Any, text: str, route, user_id: int | None) -> bool:
        if user_id is None or not text:
            return False

        cache = await self._phishing.ensure_loaded(route.tenant_id)
        if not cache.patterns:
            return False
        hit = self._phishing.find_match(text, cache)
        if hit is None:
            return False

        # Пустой mid ломает дедуп по (chat_id, external_message_id) — генерим
        # uuid, чтобы нарушение не потерялось молча.
        mid = self._mid_or_generated(event)
        sender_name = self._extract_sender_name(event)
        sender_username = self._extract_sender_username(event)
        ts = datetime.now(tz=timezone.utc)

        log.info(
            "phishing.violation",
            chat_id=route.external_chat_id, mid=mid,
            sender=redact_name(sender_name), user_id=user_id,
            pattern_id=str(hit.pattern_id), pattern=hit.pattern,
            kind=hit.kind.value, fragment=hit.fragment,
        )

        action = await self._phishing.record_violation(
            tenant_id=route.tenant_id,
            chat_id=route.chat_id,
            external_user_id=user_id,
            external_message_id=mid,
            matched=[hit.pattern],
            ts=ts,
            message_text=text,
            author_name=sender_name if sender_name != "пользователь" else None,
            author_username=sender_username,
            pattern_id=hit.pattern_id,
            pattern=hit.pattern,
            kind=hit.kind,
            fragment=hit.fragment,
        )
        if action is None:
            return True  # дубль webhook
        if action == "whitelisted":
            return True

        msg = getattr(event, "message", None)
        deleted = False
        if msg is not None:
            try:
                await msg.delete()
                deleted = True
                log.info("phishing.deleted", chat_id=route.external_chat_id, mid=mid)
            except Exception as exc:
                log.warning(
                    "phishing.delete_failed",
                    chat_id=route.external_chat_id, mid=mid, error=str(exc),
                )

        try:
            warn = self._format_phishing_warning(sender_name, deleted)
            await self.bot.send_message(chat_id=route.external_chat_id, text=warn)
            log.info("phishing.warning_sent", chat_id=route.external_chat_id)
        except Exception as exc:
            log.exception("phishing.warning_failed", error=str(exc))

        return True

    @staticmethod
    def _format_phishing_warning(sender_name: str, deleted: bool) -> str:
        delete_part = "Сообщение удалено." if deleted else "Удалить не удалось — нужны права администратора."
        return (
            f"⚠️ {sender_name}, фишинговые и подозрительные ссылки запрещены. "
            f"{delete_part} Если это ошибка — обратитесь к администратору УК."
        )

    # ──────────────────────────────────────────────────────────────────
    # Module: Moderation
    # ──────────────────────────────────────────────────────────────────

    async def _maybe_moderate(self, event: Any, text: str, route, user_id: int | None) -> bool:
        # Допустимый сужающий фильтр через .env (опционально — для отладки)
        if settings.moderation_chat_id and route.external_chat_id != settings.moderation_chat_id:
            return False
        if user_id is None or not text:
            return False

        cache = await self._moderation.ensure_loaded(route.tenant_id)
        if not cache.words or cache.policy is None or not cache.policy.active:
            return False
        hits = self._moderation.find_matches(text, cache.words)
        if not hits:
            return False

        mid = self._mid_or_generated(event)
        sender_name = self._extract_sender_name(event)
        sender_username = self._extract_sender_username(event)
        ts = datetime.now(tz=timezone.utc)

        log.info(
            "moderation.violation",
            chat_id=route.external_chat_id, mid=mid,
            sender=redact_name(sender_name), user_id=user_id, hits=hits,
        )

        result = await self._moderation.record_and_sanction(
            tenant_id=route.tenant_id,
            chat_id=route.chat_id,
            external_user_id=user_id,
            external_message_id=mid,
            hits=hits, ts=ts,
            message_text=text,
            author_name=sender_name if sender_name != "пользователь" else None,
            author_username=sender_username,
        )

        if result is None:
            return True  # дубль webhook

        msg = getattr(event, "message", None)
        deleted = False
        if result.action not in ("whitelisted", "shadow"):
            try:
                await msg.delete()
                deleted = True
                log.info("moderation.deleted", chat_id=route.external_chat_id, mid=mid)
            except Exception as exc:
                log.warning(
                    "moderation.delete_failed",
                    chat_id=route.external_chat_id, mid=mid, error=str(exc),
                )

        if (
            result.action == "mute"
            and self._redis is not None
            and result.mute_until is not None
        ):
            try:
                await apply_redis_mute(
                    self._redis,
                    external_chat_id=route.external_chat_id,
                    external_user_id=user_id,
                    mute_until=result.mute_until,
                    now_ts=ts,
                )
            except Exception as exc:
                log.warning("moderation.redis_mirror_failed", error=str(exc))
        elif result.action == "mute" and result.mute_until is None and self._redis is not None:
            try:
                await self._redis.set(
                    f"mute:{route.external_chat_id}:{user_id}", "1"
                )
            except Exception:
                pass

        # Ban как верхняя ступень шкалы: исключение из чата с запретом возврата.
        # Ban через Bot API не снимается — только в клиенте MAX (см. записку).
        banned = False
        if result.action == "ban":
            try:
                await self.bot.kick_chat_member(route.external_chat_id, user_id, block=True)
                banned = True
                log.info("moderation.ban_executed",
                         chat_id=route.external_chat_id, user_id=user_id)
            except Exception as exc:
                log.warning("moderation.ban_failed",
                            chat_id=route.external_chat_id, user_id=user_id, error=str(exc))

        if result.action == "whitelisted":
            return True
        if result.action == "shadow":
            return True
        try:
            mute_scale = (
                getattr(cache.policy, "mute_scale", None) if cache.policy else None
            )
            warn = self._format_warning(sender_name, result, deleted, mute_scale, banned=banned)
            await self.bot.send_message(chat_id=route.external_chat_id, text=warn)
            log.info("moderation.warning_sent", chat_id=route.external_chat_id, level=result.level)
        except Exception as exc:
            log.exception("moderation.warning_failed", error=str(exc))

        return True

    @staticmethod
    def _format_warning(
        sender_name: str, result, deleted: bool, mute_scale: dict | None = None,
        banned: bool = False,
    ) -> str:
        delete_part = "Сообщение удалено." if deleted else "Удалить не удалось — нужны права администратора."
        if result.action == "warn":
            base = (
                f"⚠️ {sender_name}, ненормативная лексика запрещена. "
                f"Это нарушение №{result.level}. {delete_part}"
            )
        elif result.action == "ban":
            tail = (
                "Вы исключены из чата за повторные нарушения."
                if banned
                else "По правилам положено исключение из чата, но не хватило прав администратора."
            )
            base = f"⛔ {sender_name}, нарушение №{result.level}. {tail} {delete_part}"
        elif result.action == "mute":
            if result.duration_minutes is None:
                tail = "Блокировка без срока — до ручного снятия администратором."
            else:
                hours = result.duration_minutes // 60
                if hours >= 1:
                    tail = f"Блокировка на {hours} ч."
                else:
                    tail = f"Блокировка на {result.duration_minutes} мин."
            base = (
                f"⚠️ {sender_name}, нарушение №{result.level}. {tail} {delete_part}"
            )
        else:
            base = f"⚠️ {sender_name}, нарушение."

        # Эскалация — какой штраф грозит за следующее нарушение
        preview = _next_rule_preview(mute_scale, result.level)
        if preview:
            base += f"\n{preview}"

        # Подсказка про разблокировку через ЛС — только при mute
        if result.action == "mute":
            base += "\nНе согласны? Напишите мне в личку «разблок» — заявка уйдёт администратору УК."

        return base

    async def _is_user_muted(self, route, external_chat_id: int, user_id: int) -> bool:
        """Soft-mute pre-check: positive-ключ → negative-кэш → БД.

        Redis — не источник правды, а кэш: при потере ключей активные по
        `MuteState` муты переставали применяться. Порядок специально такой,
        чтобы не ходить в БД на каждое сообщение:
        1. `mute:{chat}:{user}` — действующий мут;
        2. `mute-neg:{chat}:{user}` — недавно проверили БД, мута нет (TTL 60с);
        3. только теперь БД (`active_mute_clause`), с прогревом ключа.

        Ошибка Redis — fail-open (как раньше): не блокируем всех подряд.
        """
        assert self._redis is not None
        positive_key = f"mute:{external_chat_id}:{user_id}"
        negative_key = f"mute-neg:{external_chat_id}:{user_id}"
        try:
            if await self._redis.exists(positive_key):
                return True
            if await self._redis.exists(negative_key):
                return False
        except Exception as exc:
            log.warning("mute.check_failed", error=str(exc))
            return False
        return await self._mute_from_db(
            route,
            external_chat_id=external_chat_id,
            user_id=user_id,
            positive_key=positive_key,
            negative_key=negative_key,
        )

    async def _mute_from_db(
        self,
        route,
        *,
        external_chat_id: int,
        user_id: int,
        positive_key: str,
        negative_key: str,
    ) -> bool:
        """Lazy-фолбэк в БД, когда ключей в Redis нет.

        Нашёл активный мут — прогревает `mute:{chat}:{user}` (TTL до
        `mute_until`, бессрочный — без TTL), чтобы следующий pre-check не
        ходил в БД. Не нашёл — ставит negative-кэш на `_MUTE_NEGATIVE_TTL`.
        """
        assert self._redis is not None
        now = datetime.now(tz=timezone.utc)
        try:
            async with AsyncSessionLocal() as s:
                mute = (
                    await s.execute(
                        select(MuteState)
                        .where(
                            MuteState.chat_id == route.chat_id,
                            MuteState.external_user_id == user_id,
                            active_mute_clause(now),
                        )
                        .limit(1)
                    )
                ).scalars().first()
        except Exception as exc:
            log.warning(
                "mute.db_check_failed",
                chat_id=external_chat_id, user_id=user_id, error=str(exc),
            )
            return False

        if mute is None:
            try:
                await self._redis.setex(negative_key, _MUTE_NEGATIVE_TTL, "1")
            except Exception as exc:
                log.warning("mute.negative_cache_failed", error=str(exc))
            return False

        until = mute.mute_until
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        try:
            if until is None:
                await self._redis.set(positive_key, "1")
            else:
                ttl = max(1, int((until - now).total_seconds()))
                await self._redis.setex(positive_key, ttl, "1")
        except Exception as exc:
            log.warning("mute.warm_failed", error=str(exc))
        log.info(
            "mute.db_fallback_hit",
            chat_id=external_chat_id, user_id=user_id,
            level=mute.level, mute_until=until.isoformat() if until else None,
        )
        return True

    # ──────────────────────────────────────────────────────────────────
    # Module: Emergency
    # ──────────────────────────────────────────────────────────────────

    async def _maybe_emergency(self, event: Any, text: str, route, user_id: int | None) -> bool:
        # Опциональный сужающий фильтр через .env
        if settings.emergency_chat_id and route.external_chat_id != settings.emergency_chat_id:
            return False
        if not text or self._redis is None:
            return False

        cache = await self._emergency.ensure_loaded(route.tenant_id)
        if not cache.topics:
            return False
        local_time = datetime.now(tz=self._tz).time()
        hit = self._emergency.find_topic(text, local_time, cache)
        if hit is None:
            return False
        topic, trigger = hit

        mid = self._mid_or_generated(event)

        cd_key = f"cd:emergency:{route.external_chat_id}:{topic.id}"
        try:
            already = await self._redis.exists(cd_key)
        except Exception as exc:
            log.exception("emergency.redis_error", error=str(exc))
            already = False

        if already:
            await self._emergency.record_log(
                tenant_id=route.tenant_id,
                chat_id=route.chat_id,
                topic_id=topic.id,
                external_user_id=user_id or 0,
                source_message_id=mid,
                matched_phrase=trigger.phrase,
                status="skipped_cooldown",
                skipped_reason="cooldown",
            )
            log.info(
                "emergency.skipped",
                reason="cooldown", chat_id=route.external_chat_id,
                topic=topic.name, phrase=trigger.phrase, mid=mid,
            )
            return True

        recorded = await self._emergency.record_log(
            tenant_id=route.tenant_id,
            chat_id=route.chat_id,
            topic_id=topic.id,
            external_user_id=user_id or 0,
            source_message_id=mid,
            matched_phrase=trigger.phrase,
            status="responded",
        )
        if not recorded:
            log.info("emergency.duplicate_webhook", mid=mid)
            return True

        # Контакты — для КОНКРЕТНОГО бота: у юрлица со своей АДС она
        # переопределяет общую запись кабинета.
        rendered = self._emergency.render(
            topic.response_template, cache.contacts_for(route.bot_id)
        )
        try:
            await self.bot.send_message(chat_id=route.external_chat_id, text=rendered)
            log.info(
                "emergency.responded",
                chat_id=route.external_chat_id,
                topic=topic.name, phrase=trigger.phrase, mid=mid,
            )
        except Exception as exc:
            log.exception(
                "emergency.send_failed",
                chat_id=route.external_chat_id, topic=topic.name, error=str(exc),
            )
            return True

        try:
            await self._redis.setex(cd_key, topic.cooldown_seconds, "1")
        except Exception as exc:
            log.warning("emergency.cooldown_set_failed", error=str(exc))

        return True

    # ──────────────────────────────────────────────────────────────────
    # ИИ-помощник (DM)
    # ──────────────────────────────────────────────────────────────────

    async def _ai_rate_limit_ok(
        self, tenant_id: uuid.UUID, user_id: int
    ) -> bool:
        """Проверяет два окна (per-user и per-tenant) в Redis.

        Использует INCR + EXPIRE при первом инкременте — стандартный pattern.
        При недоступности Redis — пропускаем (better-safe-than-sorry, лучше
        ответить чем оставить пользователя без обратной связи).
        """
        if self._redis is None:
            return True
        try:
            user_key = f"ratelimit:ai:user:{tenant_id}:{user_id}"
            tenant_key = f"ratelimit:ai:tenant:{tenant_id}"
            # User-window
            user_n = await self._redis.incr(user_key)
            if user_n == 1:
                await self._redis.expire(user_key, _AI_RATE_LIMIT_WINDOW_SEC)
            if user_n > _AI_USER_LIMIT_PER_HOUR:
                return False
            # Tenant-window
            tenant_n = await self._redis.incr(tenant_key)
            if tenant_n == 1:
                await self._redis.expire(tenant_key, _AI_RATE_LIMIT_WINDOW_SEC)
            if tenant_n > _AI_TENANT_LIMIT_PER_HOUR:
                return False
            return True
        except Exception as exc:
            log.warning("ai.rate_limit_check_failed", error=str(exc))
            return True

    async def _ai_log_insert(
        self,
        *,
        tenant_id: uuid.UUID,
        user_id: int | None,
        source: str,
        question: str,
        answer_text: str,
        latency_ms: int,
        model: str,
        fallback: bool,
    ) -> None:
        try:
            async with AsyncSessionLocal() as s:
                s.add(
                    AiLog(
                        tenant_id=tenant_id,
                        external_user_id=user_id,
                        source=source,
                        question_text=question[:2000],
                        answer_text=answer_text[:2000],
                        latency_ms=latency_ms,
                        model=model,
                        fallback=fallback,
                    )
                )
                await s.commit()
        except Exception as exc:
            log.warning("ai.log_insert_failed", error=str(exc))

    async def _maybe_ai_reply(self, text: str, route, user_id: int, *, source: str) -> bool:
        """Общая логика ответа ИИ — для ЛС (`source='dm'`) и для @mention
        в групповом чате (`source='mention'`).

        Тихо игнорирует если ai_enabled=false (бот молчит как раньше).
        Шлёт вежливый отказ при превышении лимита.
        Никогда не raise — всё в try/except, в худшем случае пишем warning в лог.

        Возвращает True если что-то отправили (включая rate-limit-ответ),
        False если ИИ выключен / текст слишком короткий — caller может
        упасть в свой fallback.
        """
        text = (text or "").strip()
        if len(text) < _AI_MIN_TEXT_LEN:
            return False

        try:
            ctx = await ai_get_context(route.tenant_id, route.bot_id)
        except Exception:
            log.exception("ai.context_failed", tenant_id=str(route.tenant_id), source=source)
            return False
        if not ctx.ai_enabled:
            return False  # ИИ выключен для тенанта

        if not await self._ai_rate_limit_ok(route.tenant_id, user_id):
            log.info(
                "ai.rate_limited",
                tenant_id=str(route.tenant_id), user_id=user_id, source=source,
            )
            try:
                await self.bot.send_message(
                    chat_id=route.external_chat_id, text=_AI_RATE_LIMIT_REPLY
                )
            except Exception as exc:
                log.warning("ai.send_ratelimit_failed", error=str(exc))
            return True

        try:
            ans = await answer_for_tenant(route.tenant_id, text, bot_id=route.bot_id)
        except Exception:
            log.exception("ai.answer_failed", tenant_id=str(route.tenant_id), source=source)
            return False

        try:
            await self.bot.send_message(chat_id=route.external_chat_id, text=ans.text)
        except Exception as exc:
            log.warning("ai.send_failed", error=str(exc), source=source)

        await self._ai_log_insert(
            tenant_id=route.tenant_id,
            user_id=user_id,
            source=source,
            question=text,
            answer_text=ans.text,
            latency_ms=ans.latency_ms,
            model=ans.model,
            fallback=ans.fallback,
        )

        try:
            await write_audit_autocommit(
                tenant_id=route.tenant_id,
                actor_user_id=None,  # системное действие бота
                action="ai.query",
                target_type="ai_log",
                payload={
                    "source": source,
                    "external_user_id": user_id,
                    "latency_ms": ans.latency_ms,
                    "fallback": ans.fallback,
                    "model": ans.model,
                    "prompt_len": len(text),
                    "response_len": len(ans.text),
                },
            )
        except Exception as exc:
            log.warning("ai.audit_failed", error=str(exc), source=source)

        log.info(
            "ai.answered",
            tenant_id=str(route.tenant_id), user_id=user_id,
            latency_ms=ans.latency_ms, fallback=ans.fallback, model=ans.model, source=source,
        )
        return True

    # ──────────────────────────────────────────────────────────────────
    # Helpers (extractors)
    # ──────────────────────────────────────────────────────────────────

    @staticmethod
    def _extract_chat_id(event: Any) -> int | None:
        msg = getattr(event, "message", None)
        if msg is None:
            return None
        rec = getattr(msg, "recipient", None)
        if rec is None:
            return None
        return getattr(rec, "chat_id", None)

    @staticmethod
    def _extract_chat_type(event: Any) -> str | None:
        msg = getattr(event, "message", None)
        rec = getattr(msg, "recipient", None) if msg is not None else None
        return getattr(rec, "chat_type", None) if rec is not None else None

    @staticmethod
    def _sender_is_bot(event: Any) -> bool:
        msg = getattr(event, "message", None)
        sender = getattr(msg, "sender", None) if msg is not None else None
        return bool(getattr(sender, "is_bot", False)) if sender is not None else False

    @staticmethod
    def _extract_sender_id(event: Any) -> int | None:
        msg = getattr(event, "message", None)
        sender = getattr(msg, "sender", None) if msg is not None else None
        return getattr(sender, "user_id", None) if sender is not None else None

    @staticmethod
    def _extract_sender_name(event: Any) -> str:
        msg = getattr(event, "message", None)
        sender = getattr(msg, "sender", None) if msg is not None else None
        if sender is None:
            return "пользователь"
        first = (getattr(sender, "first_name", None) or "").strip()
        last = (getattr(sender, "last_name", None) or "").strip()
        full = " ".join(p for p in (first, last) if p)
        return full or "пользователь"

    @staticmethod
    def _extract_sender_username(event: Any) -> str | None:
        msg = getattr(event, "message", None)
        sender = getattr(msg, "sender", None) if msg is not None else None
        if sender is None:
            return None
        u = getattr(sender, "username", None)
        return u.strip() if isinstance(u, str) and u.strip() else None

    @staticmethod
    def _extract_text(event: Any) -> str | None:
        msg = getattr(event, "message", None)
        if msg is None:
            return None
        text = getattr(msg, "text", None)
        if text:
            return text
        body = getattr(msg, "body", None)
        if body is not None:
            return getattr(body, "text", None)
        return None

    @staticmethod
    def _extract_mid(event: Any) -> str | None:
        msg = getattr(event, "message", None)
        body = getattr(msg, "body", None) if msg is not None else None
        return getattr(body, "mid", None) if body is not None else None

    @staticmethod
    def _mid_or_generated(event: Any) -> str:
        """`external_message_id` для дедупа: пустой mid → сгенерированный uuid.

        Уникальные индексы `uq_violation_chat_msg` и
        `uq_emtriggerlog_chat_msg_topic` иначе считают все сообщения без mid
        в чате одним и тем же «повтором webhook» — санкция и аварийный ответ
        теряются молча.
        """
        return MaxAdapter._extract_mid(event) or str(uuid.uuid4())

    # ──────────────────────────────────────────────────────────────────
    # Lifecycle
    # ──────────────────────────────────────────────────────────────────

    async def run(self) -> None:
        # Узнаём свой bot_external_id и username (через MAX get_me)
        try:
            me = await self.bot.get_me()
            if self._bot_external_id is None:
                self._bot_external_id = getattr(me, "user_id", None)
            self._bot_username = (
                getattr(me, "username", None) or getattr(me, "name", None)
            )
            self._bot_first_name = getattr(me, "first_name", None)
            log.info(
                "max.bot.get_me",
                bot_external_id=self._bot_external_id,
                bot_username=self._bot_username,
                bot_first_name=self._bot_first_name,
            )
        except Exception as exc:
            log.exception("max.bot.get_me_failed", error=str(exc))
            raise

        if self._bot_external_id is None:
            raise RuntimeError("Could not determine bot_external_id")

        self._router = RouteResolver(bot_external_id=int(self._bot_external_id))
        await self._router.init()

        # Планировщик забирает только рассылки этого бота — иначе бот одной УК
        # заберёт чужую рассылку и не сможет её доставить.
        self._scheduler = BroadcastScheduler(
            executor=self._executor, bot_id=self._router.bot_id
        )
        self._scheduler.start()

        log.info("max.polling.starting")
        try:
            await self.dp.start_polling(self.bot)
        except asyncio.CancelledError:
            log.info("max.polling.cancelled")
            raise
        except Exception as exc:
            log.exception("max.polling.crashed", error=str(exc))
            raise
        finally:
            log.info("max.polling.exited")

    async def stop(self) -> None:
        log.info("max.polling.stop_requested")
        try:
            if self._scheduler is not None:
                await self._scheduler.stop()
        except Exception as exc:
            log.warning("max.scheduler.stop_error", error=str(exc))
        try:
            await self.dp.stop_polling()
        except Exception as exc:
            log.warning("max.polling.stop_error", error=str(exc))
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception as exc:
                log.warning("max.redis.close_error", error=str(exc))
