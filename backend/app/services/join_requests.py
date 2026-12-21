"""Заявки жителей на вступление в чат дома (из лички бота).

Житель пишет боту в ЛС «вступить в чат дома» → бот ведёт короткий диалог
(ФИО → основание → адрес) → заявка уходит оператору Службы в веб-консоль.
Оператор одобряет (бот добавляет жителя в выбранный чат) или отклоняет —
решение приходит жителю в ЛС.

Диалог (FSM) хранится в Redis (живёт 1 ч между шагами) через собственный
state-machine. Адрес сопоставляется с чатами реестра (geo_address/title) —
подсказка оператору (matched_chat_id).
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.db.models.core import Chat
from app.db.models.region import JoinRequest
from app.db.session import AsyncSessionLocal

log = structlog.get_logger()

# Триггер старта заявки — подстроки (case-insensitive).
_JOIN_TRIGGERS = (
    "вступить в чат",
    "вступить в домовый чат",
    "заявка на вступление",
    "добавьте в чат",
    "добавить в чат",
    "хочу в чат дома",
    "попасть в чат",
    "примите в чат",
    "запись в чат",
)

_CANCEL_WORDS = ("отмена", "cancel", "/cancel", "отменить")

# Лимит одновременно открытых заявок от одного пользователя.
_MAX_PENDING_PER_USER = 3
_FSM_TTL_SECONDS = 3600


def is_join_request_trigger(text: str | None) -> bool:
    if not text:
        return False
    s = text.lower()
    return any(t in s for t in _JOIN_TRIGGERS)


def _fsm_key(tenant_id: uuid.UUID, user_id: int) -> str:
    return f"joinreq:fsm:{tenant_id}:{user_id}"


@dataclass
class FsmState:
    step: str  # fullname | reason | address
    full_name: str | None = None
    reason: str | None = None


async def _load_state(redis: Redis, tenant_id: uuid.UUID, user_id: int) -> FsmState | None:
    raw = await redis.get(_fsm_key(tenant_id, user_id))
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return FsmState(
            step=data.get("step", "fullname"),
            full_name=data.get("full_name"),
            reason=data.get("reason"),
        )
    except Exception:
        return None


async def _save_state(redis: Redis, tenant_id: uuid.UUID, user_id: int, state: FsmState) -> None:
    await redis.set(
        _fsm_key(tenant_id, user_id),
        json.dumps({"step": state.step, "full_name": state.full_name, "reason": state.reason},
                   ensure_ascii=False),
        ex=_FSM_TTL_SECONDS,
    )


async def _clear_state(redis: Redis, tenant_id: uuid.UUID, user_id: int) -> None:
    await redis.delete(_fsm_key(tenant_id, user_id))


async def match_chat(session, *, tenant_id: uuid.UUID, address: str) -> Chat | None:
    """Подобрать чат дома по адресу из заявки.

    Эвристика: выделяем номер дома (число + возможная буква/дробь) и самое
    длинное слово улицы; ищем активные групповые чаты, где оба фрагмента
    встречаются в geo_address или title.
    """
    nums = re.findall(r"\d+\s*[а-яА-Я]?(?:\s*/\s*\d+)?", address)
    words = [w for w in re.findall(r"[А-Яа-яЁёA-Za-z-]{4,}", address)
             if w.lower() not in ("улица", "дом", "город", "квартира", "проспект",
                                  "переулок", "бульвар", "микрорайон")]
    street = max(words, key=len) if words else None

    q = select(Chat).where(
        Chat.tenant_id == tenant_id,
        Chat.is_active.is_(True),
        Chat.status == "active",
        Chat.chat_type != "dialog",
    )
    chats = list((await session.execute(q)).scalars().all())

    def haystack(c: Chat) -> str:
        return f"{c.geo_address or ''} {c.title or ''}".lower()

    best: Chat | None = None
    for c in chats:
        hay = haystack(c)
        num_ok = bool(nums) and any(n.lower().replace(" ", "") in hay.replace(" ", "") for n in nums)
        street_ok = street is not None and street.lower() in hay
        if num_ok and street_ok:
            return c  # точное попадание: улица + номер
        if num_ok and best is None:
            best = c  # хотя бы номер дома
    if best is not None:
        return best
    if street is not None:
        for c in chats:
            if street.lower() in haystack(c):
                return c
    return None


async def handle_dm(
    redis: Redis | None,
    *,
    tenant_id: uuid.UUID,
    bot_id: uuid.UUID,
    external_user_id: int,
    external_chat_id_dm: int,
    account_name: str | None,
    text: str,
) -> str | None:
    """Шаг диалога заявки. Возвращает ответ пользователю или None, если
    сообщение не относится к сценарию заявки (caller продолжает конвейер).

    Никогда не raise — сценарий жителя не должен валить поллер.
    """
    if redis is None:
        return None
    text = (text or "").strip()
    try:
        state = await _load_state(redis, tenant_id, external_user_id)
    except Exception as exc:
        log.warning("joinreq.fsm_load_failed", error=str(exc))
        return None

    lowered = text.lower()

    # Отмена на любом шаге.
    if state is not None and lowered in _CANCEL_WORDS:
        await _clear_state(redis, tenant_id, external_user_id)
        return "❌ Заявка отменена. Чтобы подать новую — напишите «вступить в чат дома»."

    if state is None:
        if not is_join_request_trigger(text):
            return None
        # Лимит открытых заявок.
        async with AsyncSessionLocal() as s:
            pending = (await s.execute(select(func.count(JoinRequest.id)).where(
                JoinRequest.tenant_id == tenant_id,
                JoinRequest.external_user_id == external_user_id,
                JoinRequest.status == "pending",
            ))).scalar_one()
        if pending >= _MAX_PENDING_PER_USER:
            return (
                f"⏳ У вас уже {_MAX_PENDING_PER_USER} заявки на рассмотрении. "
                "Дождитесь решения оператора."
            )
        await _save_state(redis, tenant_id, external_user_id, FsmState(step="fullname"))
        return (
            "📝 Заявка на добавление в чат дома.\n\n"
            "Укажите ваши ФИО (полностью).\n"
            "Для отмены напишите «отмена»."
        )

    if not text:
        return "⚠️ Пустое сообщение. Введите текст или «отмена»."

    if state.step == "fullname":
        if len(text) < 5 or len(text.split()) < 2:
            return "⚠️ Укажите ФИО полностью (фамилия и имя), или «отмена»."
        state.full_name = text[:255]
        state.step = "reason"
        await _save_state(redis, tenant_id, external_user_id, state)
        return (
            "📋 Укажите основание для добавления в чат дома\n"
            "(например: «собственник кв. 5», «наниматель по договору соцнайма», "
            "«представитель собственника»)."
        )

    if state.step == "reason":
        if len(text) < 3:
            return "⚠️ Основание не может быть пустым. Введите текст или «отмена»."
        state.reason = text[:1000]
        state.step = "address"
        await _save_state(redis, tenant_id, external_user_id, state)
        return "🏠 Укажите адрес дома (город/район, улица, номер дома):"

    if state.step == "address":
        if len(text) < 5:
            return "⚠️ Укажите адрес полностью (улица, номер дома), или «отмена»."
        address = text[:255]
        await _clear_state(redis, tenant_id, external_user_id)
        created_id, matched_title = await _create_request(
            tenant_id=tenant_id,
            bot_id=bot_id,
            external_user_id=external_user_id,
            external_chat_id_dm=external_chat_id_dm,
            account_name=account_name,
            full_name=state.full_name or "",
            reason=state.reason or "",
            address=address,
        )
        if created_id is None:
            return "❌ Не удалось сохранить заявку. Попробуйте позже."
        matched_part = (
            f"\nПодобран чат: «{matched_title}» — оператор проверит и добавит вас."
            if matched_title else
            "\nОператор подберёт чат по адресу и добавит вас."
        )
        return (
            "✅ Заявка отправлена оператору.\n"
            f"{matched_part}\n\n"
            "Важно: в настройках приватности MAX разрешите приглашение в чаты "
            "(«Пригласить в чат» — «Могут все»), иначе бот не сможет вас добавить.\n"
            "О решении сообщу сюда же."
        )

    # Неизвестный шаг — сбрасываем.
    await _clear_state(redis, tenant_id, external_user_id)
    return None


async def _create_request(
    *,
    tenant_id: uuid.UUID,
    bot_id: uuid.UUID,
    external_user_id: int,
    external_chat_id_dm: int,
    account_name: str | None,
    full_name: str,
    reason: str,
    address: str,
) -> tuple[uuid.UUID | None, str | None]:
    """Создать заявку + подобрать чат + уведомить операторов (email)."""
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                matched = await match_chat(s, tenant_id=tenant_id, address=address)
                req = JoinRequest(
                    tenant_id=tenant_id,
                    bot_id=bot_id,
                    external_user_id=external_user_id,
                    external_chat_id_dm=external_chat_id_dm,
                    account_name=account_name,
                    full_name=full_name,
                    reason=reason,
                    address=address,
                    matched_chat_id=matched.id if matched else None,
                    status="pending",
                )
                s.add(req)
                await s.flush()
                from app.services.audit_service import write_audit
                await write_audit(
                    s,
                    tenant_id=tenant_id,
                    actor_user_id=None,
                    action="joinreq.create",
                    target_type="join_request",
                    target_id=str(req.id),
                    payload={
                        "external_user_id": external_user_id,
                        "address": address,
                        "matched_chat_id": str(matched.id) if matched else None,
                    },
                )
                req_id = req.id
                matched_title = matched.title if matched else None

        import asyncio as _asyncio
        _asyncio.create_task(_notify_admins(
            tenant_id=tenant_id, full_name=full_name, address=address,
            matched_title=matched_title,
        ))
        log.info("joinreq.created", tenant_id=str(tenant_id),
                 external_user_id=external_user_id, matched=bool(matched_title))
        return req_id, matched_title
    except Exception:
        log.exception("joinreq.create_failed", tenant_id=str(tenant_id))
        return None, None


async def _notify_admins(
    *, tenant_id: uuid.UUID, full_name: str, address: str, matched_title: str | None
) -> None:
    """Email активным tenant_admin+ тенанта о новой заявке (как у unblock)."""
    try:
        from app.config import settings
        from app.db.models.core import Tenant, User, UserRole
        from app.services.email_service import send_email

        async with AsyncSessionLocal() as s:
            tenant_row = (await s.execute(
                select(Tenant).where(Tenant.id == tenant_id)
            )).scalar_one_or_none()
            if tenant_row is None:
                return
            admins = (await s.execute(
                select(User).where(
                    User.tenant_id == tenant_id,
                    User.is_active.is_(True),
                    User.role.in_([UserRole.tenant_admin, UserRole.superadmin]),
                )
            )).scalars().all()

        emails = [u.email for u in admins if u.email and "@" in u.email]
        if not emails:
            return

        url = f"{settings.platform_base_url.rstrip('/')}/region/join-requests"
        matched_part = f"\nПодобранный чат: «{matched_title}»." if matched_title else ""
        await send_email(
            to=emails,
            subject=f"[Домовой Макс · {tenant_row.name}] Заявка на вступление в чат дома",
            body_text=(
                f"Здравствуйте.\n\n"
                f"Житель {full_name} просит добавить его в чат дома.\n"
                f"Адрес: {address}.{matched_part}\n\n"
                f"Открыть заявки:\n{url}\n\n"
                f"— «Домовой Макс»"
            ),
        )
    except Exception:
        log.exception("joinreq.notify_failed", tenant_id=str(tenant_id))
