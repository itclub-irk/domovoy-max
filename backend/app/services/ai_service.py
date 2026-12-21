"""ИИ-помощник: HTTP-клиент к Ollama + сборка контекста + `answer_for_tenant`.

Шаг 3 MVP: контекст собирается из БД (Tenant + EmergencyTopic + EmergencyContact + FaqEntry)
с кэшем 60 секунд на tenant_id.

Основные решения ИИ-помощника:
- Модель: qwen3.5:4b с `think:false` на уровне payload (не в options).
  Без этого qwen3-серия уходит в thinking-режим и `message.content` приходит пустым.
- Температура 0.1 — строгое следование промпту, минимум вольностей.
- num_predict 400 — с запасом, чтобы не обрезало 2-3-строчный ответ.
- Таймаут 8с по умолчанию — UX-граница «бот завис», fallback не raise.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass

import httpx
import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models.ai import FaqEntry
from app.db.models.core import Bot, Tenant
from app.db.models.emergency import EmergencyContact
from app.db.session import AsyncSessionLocal
from app.services.ai_prompts import FALLBACK_MESSAGE, build_system_prompt

log = structlog.get_logger()


# Жёсткие пределы на длину контента — защита от мусорного ввода и от
# гигантских ответов модели (даже при num_predict промпт может схалтурить).
MAX_USER_TEXT_LEN = 500
MAX_RESPONSE_LEN = 800

# Кэш собранного контекста по tenant_id. TTL короткий — чтобы изменения
# в FAQ/контактах через UI быстро докатывались до промптов без рестарта.
_CONTEXT_TTL_SEC = 60.0


@dataclass
class AiAnswer:
    """Результат вызова LLM. fallback=True — был сбой или пустой ответ,
    text = FALLBACK_MESSAGE; иначе text — реальный ответ модели."""

    text: str
    latency_ms: int
    fallback: bool
    model: str


@dataclass
class AiContext:
    """Собранный контекст тенанта для системного промпта LLM."""

    tenant_id: uuid.UUID
    tenant_name: str
    tenant_description: str | None
    context_json: str
    fetched_at: float
    ai_enabled: bool
    ai_model: str | None


# Ключ — (tenant_id, bot_id): контакты бывают пер-ботовыми (своя АДС у второго
# юрлица УК), поэтому один контекст на кабинет больше не корректен.
_context_cache: dict[tuple[uuid.UUID, uuid.UUID | None], AiContext] = {}
_context_lock = asyncio.Lock()


def _format_phone(phone: str | None) -> str | None:
    """Контакт со статусом `pending` (УК ещё не дала реального номера) не
    попадает в справочник — модель не должна выдавать его жителю."""
    if not phone:
        return None
    phone = phone.strip()
    if phone.lower() in ("pending", "tbd", "—", "-"):
        return None
    return phone


async def _load_context(
    session: AsyncSession, tenant_id: uuid.UUID, bot_id: uuid.UUID | None = None
) -> AiContext:
    """Читает все источники справочника из БД и формирует AiContext.

    `bot_id` задан — контакты берутся действующие для этого бота: общие записи
    кабинета плюс его переопределения (своя АДС юрлица выигрывает у общей).
    Без него в контекст попали бы АДС обоих юрлиц, и ИИ мог назвать чужую.
    """
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found")

    ai_block = (tenant.settings or {}).get("ai") or {}
    ai_enabled = bool(ai_block.get("enabled", False))
    ai_model = ai_block.get("model") or None

    # Личность бота: если у бота задано своё имя/описание — представляемся им
    # (второе юрлицо в кабинете отвечает как своё юрлицо, а не как первое).
    bot = None
    if bot_id is not None:
        bot = (
            await session.execute(select(Bot).where(Bot.id == bot_id))
        ).scalar_one_or_none()
    tenant_name = (getattr(bot, "display_name", None) or "").strip() or tenant.name
    tenant_description = (
        getattr(bot, "description", None) if bot and bot.description else tenant.description
    )

    contact_rows = (
        await session.execute(
            select(EmergencyContact)
            .where(
                EmergencyContact.tenant_id == tenant_id,
                EmergencyContact.active.is_(True),
                or_(
                    EmergencyContact.bot_id.is_(None),
                    EmergencyContact.bot_id == bot_id,
                ) if bot_id is not None else EmergencyContact.bot_id.is_(None),
            )
            .order_by(EmergencyContact.priority.desc(), EmergencyContact.name)
        )
    ).scalars().all()
    # Пер-ботовая запись вытесняет общую с тем же code — иначе в контекст уедут
    # обе АДС и ИИ выберет наугад.
    by_code: dict[str, EmergencyContact] = {}
    for c in contact_rows:
        if c.code not in by_code or c.bot_id is not None:
            by_code[c.code] = c
    contacts = sorted(by_code.values(), key=lambda c: (-c.priority, c.name))
    # FAQ бота = общие записи кабинета + свои. В отличие от контактов, дубля по
    # code тут нет — Q&A независимы и объединяются, а не вытесняются.
    faqs = (
        await session.execute(
            select(FaqEntry)
            .where(
                FaqEntry.tenant_id == tenant_id,
                FaqEntry.deleted_at.is_(None),
                or_(
                    FaqEntry.bot_id.is_(None),
                    FaqEntry.bot_id == bot_id,
                ) if bot_id is not None else FaqEntry.bot_id.is_(None),
            )
            .order_by(FaqEntry.updated_at.desc())
        )
    ).scalars().all()

    contact_items = []
    for c in contacts:
        phone = _format_phone(c.phone)
        if not phone:
            continue
        contact_items.append({"служба": c.name, "телефон": phone})

    faq_items = []
    for f in faqs:
        faq_items.append({
            "вопрос": f.question.strip(),
            "ответ": f.answer.strip(),
        })

    # emergency_topic в контекст НЕ кладём — это движок триггер-ответов
    # существующего Emergency-модуля (поиск по подстроке + cooldown),
    # его response_template содержит plaintext-placeholders типа
    # `{contact:ADS_UK}` которые LLM «доразворачивает» вымышленными номерами.
    # ИИ-помощник работает только по живым contacts + FAQ.
    context_obj = {
        "контакты_служб": contact_items,
        "часто_задаваемые_вопросы": faq_items,
    }
    context_json = json.dumps(context_obj, ensure_ascii=False, indent=2)

    return AiContext(
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        tenant_description=tenant_description,
        context_json=context_json,
        fetched_at=time.monotonic(),
        ai_enabled=ai_enabled,
        ai_model=ai_model,
    )


async def get_context(
    tenant_id: uuid.UUID,
    bot_id: uuid.UUID | None = None,
    *,
    force_refresh: bool = False,
) -> AiContext:
    """Возвращает кэшированный AiContext (TTL 60 сек) или читает из БД.

    `bot_id=None` — только общие контакты кабинета (годится для смоук-скриптов
    и статуса ИИ в UI). Для ответов жителю передавать бота, иначе он не увидит
    пер-ботовую АДС своего юрлица.
    """
    key = (tenant_id, bot_id)
    async with _context_lock:
        cached = _context_cache.get(key)
        if (
            not force_refresh
            and cached is not None
            and (time.monotonic() - cached.fetched_at) < _CONTEXT_TTL_SEC
        ):
            return cached
        async with AsyncSessionLocal() as session:
            ctx = await _load_context(session, tenant_id, bot_id)
        _context_cache[key] = ctx
        return ctx


def invalidate_context(tenant_id: uuid.UUID | None = None) -> None:
    """Сбросить кэш — для tenant_id или весь, если None.

    Вызывать при изменении настроек ИИ, FAQ-записей, emergency-контактов
    через UI/API — чтобы изменения подхватились немедленно, без ожидания TTL.

    Ключ кэша — (tenant_id, bot_id), поэтому у кабинета записей столько же,
    сколько ботов (+1 общая): чистим все его ключи, иначе бот продолжит
    отвечать по устаревшим контактам до истечения TTL.
    """
    if tenant_id is None:
        _context_cache.clear()
    else:
        for key in [k for k in _context_cache if k[0] == tenant_id]:
            _context_cache.pop(key, None)


async def answer_question(
    user_text: str,
    *,
    context_json: str,
    tenant_name: str,
    tenant_description: str | None = None,
    model: str | None = None,
) -> AiAnswer:
    """Один вызов LLM по контексту + вопросу.

    Никогда не raise — на любых ошибках Ollama (timeout/HTTP/пустой ответ)
    возвращает `AiAnswer(text=FALLBACK_MESSAGE, fallback=True, ...)`.

    На вход — text пользователя как есть. Длина >MAX_USER_TEXT_LEN — обрезаем
    до этой длины (без сообщения пользователю — это редкий хвостовой случай,
    rate-limit и фильтр коротких — на уровне адаптера в Шаге 4).
    """
    model = model or settings.ollama_default_model
    user_text = (user_text or "").strip()
    if len(user_text) > MAX_USER_TEXT_LEN:
        user_text = user_text[:MAX_USER_TEXT_LEN]

    system_prompt = build_system_prompt(
        context_json=context_json,
        tenant_name=tenant_name,
        tenant_description=tenant_description,
    )

    payload = {
        "model": model,
        "stream": False,
        "think": False,  # qwen3-серия: без этого ответ уходит в thinking-токены
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "options": {
            "temperature": 0.1,
            "num_predict": 400,
        },
    }

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=settings.ollama_timeout_sec) as client:
            resp = await client.post(
                f"{settings.ollama_base_url}/api/chat",
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, asyncio.TimeoutError) as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        log.warning(
            "ai.fallback.network",
            model=model,
            latency_ms=latency_ms,
            error=str(exc),
            err_type=type(exc).__name__,
        )
        return AiAnswer(text=FALLBACK_MESSAGE, latency_ms=latency_ms, fallback=True, model=model)

    latency_ms = int((time.monotonic() - t0) * 1000)
    msg = data.get("message") or {}
    text = (msg.get("content") or "").strip()

    if not text:
        log.warning(
            "ai.fallback.empty",
            model=model,
            latency_ms=latency_ms,
            raw_keys=list(msg.keys()),
        )
        return AiAnswer(text=FALLBACK_MESSAGE, latency_ms=latency_ms, fallback=True, model=model)

    if len(text) > MAX_RESPONSE_LEN:
        text = text[:MAX_RESPONSE_LEN].rstrip() + "…"

    log.info(
        "ai.answer",
        model=model,
        latency_ms=latency_ms,
        prompt_len=len(user_text),
        response_len=len(text),
    )
    return AiAnswer(text=text, latency_ms=latency_ms, fallback=False, model=model)


async def answer_for_tenant(
    tenant_id: uuid.UUID,
    user_text: str,
    *,
    bot_id: uuid.UUID | None = None,
    model: str | None = None,
) -> AiAnswer:
    """Высокоуровневый API: собирает контекст тенанта из БД и зовёт LLM.

    Если у тенанта в `tenants.settings.ai.model` задана модель — используется
    она (override-приоритет выше дефолта из env). Иначе — `settings.ollama_default_model`.

    НЕ проверяет `ai_enabled` — это должен делать caller (адаптер бота / API).
    Если caller хочет узнать enabled-статус — берёт из `get_context().ai_enabled`.

    `tenant_id` обязателен, контекст всегда привязан к тенанту. `bot_id` стоит
    передавать при ответе жителю: без него не подтянутся пер-ботовые контакты
    (своя АДС юрлица) и ИИ назовёт общую.
    """
    ctx = await get_context(tenant_id, bot_id)
    chosen_model = model or ctx.ai_model or settings.ollama_default_model
    return await answer_question(
        user_text,
        context_json=ctx.context_json,
        tenant_name=ctx.tenant_name,
        tenant_description=ctx.tenant_description,
        model=chosen_model,
    )
