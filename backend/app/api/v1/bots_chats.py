"""Эндпоинты /bots и /chats.

`/bots`: CRUD ботов через UI.
  - POST   /bots                  — создать (tenant_admin+), валидация get_me, лимит 5
  - PUT    /bots/{id}             — name/status (tenant_admin+)
  - POST   /bots/{id}/rotate-token — смена токена (tenant_admin+)
  - DELETE /bots/{id}             — soft (status='disabled', tenant_admin+)
  - DELETE /bots/{id}?hard=true   — физический DELETE (superadmin only)
  Все мутирующие применяются к рантайму на лету через `app.services.adapter_runtime`
  (create/возврат/rotate-token/unsubscribe → поллер поднимается; пауза/отключение/
  удаление → снимается). Рестарт web не нужен.

`/chats`: фильтр по `status` + approve/disable (см. Phase 4).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import structlog
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.v1.deps import AdminDep, SessionDep, TenantAdminDep, TenantDep
from app.crypto import decrypt, encrypt
from app.db.models.core import Bot, BotStatus, BotType, Chat, Messenger, UserRole
from app.services.audit_service import write_audit
from app.services.routing import invalidate_route_cache

log = structlog.get_logger()

router = APIRouter(tags=["bots & chats"])


# Сколько `active + paused` ботов разрешено на одного тенанта.
# Disabled не считаются (soft-deleted).
MAX_BOTS_PER_TENANT = 6


# ── DTO ──────────────────────────────────────────────────────────────────


class BotOut(BaseModel):
    id: uuid.UUID
    name: str
    username: str | None
    bot_external_id: int | None
    messenger: Messenger
    type: BotType
    status: BotStatus
    created_at: datetime
    # `True` если token_encrypted не пустой. Сам токен из API НИКОГДА не отдаём.
    token_present: bool = False
    # Пер-ботовая личность (NULL = наследовать от тенанта). name выше — админ-ярлык
    # бота; display_name — имя УК, которое видит житель.
    display_name: str | None = None
    description: str | None = None
    welcome_intro: str | None = None
    help_text: str | None = None

    model_config = {"from_attributes": True}

    @classmethod
    def from_orm_row(cls, b: Bot) -> "BotOut":
        return cls(
            id=b.id,
            name=b.name,
            username=b.username,
            bot_external_id=b.bot_external_id,
            messenger=b.messenger,
            type=b.type,
            status=b.status,
            created_at=b.created_at,
            token_present=bool(b.token_encrypted),
            display_name=b.display_name,
            description=b.description,
            welcome_intro=b.welcome_intro,
            help_text=b.help_text,
        )


class BotCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    type: BotType = BotType.multipurpose
    token: str = Field(..., min_length=10, max_length=2048)


class BotUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    status: BotStatus | None = None
    # Личность бота. Присланное поле применяется (в т.ч. пустая строка = очистить
    # в NULL → наследовать от тенанта). Непереданное — не трогаем. Различаем через
    # model_fields_set, поэтому default None и для «не задано», и для «очистить».
    display_name: str | None = Field(None, max_length=255)
    description: str | None = Field(None, max_length=2000)
    welcome_intro: str | None = Field(None, max_length=500)
    help_text: str | None = Field(None, max_length=2000)


class BotTokenRotate(BaseModel):
    token: str = Field(..., min_length=10, max_length=2048)


class BotSubscriptionOut(BaseModel):
    """Webhook-подписка бота в МАКС.

    Если у бота есть хотя бы одна подписка — МАКС шлёт события на эти URL,
    наш long-poll простаивает. Должно быть пусто.
    """
    url: str
    time: int | None = None  # ms timestamp, когда подписка установлена


class BotSubscriptionsOut(BaseModel):
    bot_id: uuid.UUID
    bot_external_id: int | None
    subscriptions: list[BotSubscriptionOut]
    polling_conflict: bool  # True если len(subscriptions) > 0


class WebhookUnsubscribe(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)


class ChatOut(BaseModel):
    id: uuid.UUID
    bot_id: uuid.UUID
    external_chat_id: int
    chat_type: str
    title: str | None
    is_active: bool
    status: str
    approved_by_user_id: uuid.UUID | None
    approved_at: datetime | None
    joined_at: datetime | None
    # Права бота: None = ещё не проверяли, True = модератор/админ, False = только участник
    bot_has_admin_rights: bool | None = None
    bot_rights_checked_at: datetime | None = None
    # Гео-привязка (трек «Служба ЖКХ ИО»): NULL = не размечено
    geo_city: str | None = None
    geo_municipality: str | None = None
    geo_district: str | None = None
    geo_address: str | None = None
    geo_uk_name: str | None = None
    # Группы (теги) чата
    group_ids: list[uuid.UUID] = []

    model_config = {"from_attributes": True}


class ChatBotRightsOut(BaseModel):
    """Результат проверки прав бота в чате через get_me_from_chat."""
    chat_id: uuid.UUID
    external_chat_id: int
    bot_has_admin_rights: bool
    bot_rights_checked_at: datetime


# ── helpers ──────────────────────────────────────────────────────────────


async def _apply_bot_runtime(request: Request, bot: Bot, token: str | None) -> None:
    """Применить изменение бота к рантайму на лету (без рестарта web).

    `token` — открытый токен, если он на руках (create/rotate); иначе берём из
    `bot.token_encrypted`. Для `active` бот (пере)запускается, иначе — снимается.
    Сбои рантайма не валят сам запрос: токен/статус уже сохранены в БД и
    подхватятся при следующем старте web.
    """
    try:
        from app.services.adapter_runtime import reload_bot_adapter
        tok = token if token is not None else (
            decrypt(bot.token_encrypted) if bot.token_encrypted else ""
        )
        await reload_bot_adapter(request.app, bot, tok)
    except Exception as exc:
        log.warning("bot.runtime_apply_failed", bot_id=str(bot.id), error=str(exc))


async def _stop_bot_runtime(request: Request, bot_id: uuid.UUID) -> None:
    """Снять поллер удалённого бота с рантайма (без рестарта web)."""
    try:
        from app.services.adapter_runtime import stop_bot_adapter
        await stop_bot_adapter(request.app, bot_id)
    except Exception as exc:
        log.warning("bot.runtime_stop_failed", bot_id=str(bot_id), error=str(exc))


async def _get_bot_subscriptions(token: str) -> list[BotSubscriptionOut]:
    """Спросить у МАКС активные webhook-подписки бота по токену.

    Возвращает список (может быть пустым). При ошибке (сеть, API) возвращает
    пустой список + лог — не валим основной поток, чтобы временный 5xx у
    МАКС не блокировал добавление бота. Истинное состояние можно проверить
    позже через GET /bots/{id}/subscriptions.
    """
    try:
        from app.services.max_factory import make_max_bot
        mb = make_max_bot(token)
        try:
            res = await mb.get_subscriptions()
            raw = getattr(res, "subscriptions", None) or []
        finally:
            try:
                await mb.close_session()
            except Exception:
                pass
        return [
            BotSubscriptionOut(
                url=getattr(s, "url", "") or "",
                time=getattr(s, "time", None),
            )
            for s in raw if getattr(s, "url", None)
        ]
    except Exception as exc:
        log.warning("bot.subscriptions_fetch_failed", error=str(exc))
        return []


async def _unsubscribe_webhook(token: str, url: str) -> None:
    """Снять webhook-подписку с бота через MAX API.

    Бросает HTTPException(502) если МАКС не подтвердил снятие. После снятия
    long-poll бота должен начать получать события — поллер перезапускается на
    лету через `_apply_bot_runtime` (без рестарта web).
    """
    try:
        from app.services.max_factory import make_max_bot
        mb = make_max_bot(token)
        try:
            res = await mb.unsubscribe_webhook(url)
            success = getattr(res, "success", False)
            if not success:
                raise HTTPException(
                    status_code=502,
                    detail=f"МАКС не подтвердил снятие подписки: {res}",
                )
        finally:
            try:
                await mb.close_session()
            except Exception:
                pass
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("bot.unsubscribe_failed", url=url, error=str(exc))
        raise HTTPException(
            status_code=502,
            detail=f"Не удалось снять подписку через МАКС: {exc}",
        )


async def _validate_token_via_get_me(token: str) -> tuple[int, str | None, str | None]:
    """Дёрнуть MAX `get_me()` одноразово, вернуть (bot_external_id, username, first_name).

    Падает HTTPException(400) если токен невалидный или MAX недоступен.
    """
    try:
        from app.services.max_factory import make_max_bot
        mb = make_max_bot(token)
        try:
            me = await mb.get_me()
        finally:
            try:
                await mb.close_session()
            except Exception:
                pass
        user_id = getattr(me, "user_id", None)
        if user_id is None:
            raise HTTPException(status_code=400, detail="Не удалось получить bot_external_id через get_me")
        username = getattr(me, "username", None) or getattr(me, "name", None)
        first_name = getattr(me, "first_name", None)
        return int(user_id), username, first_name
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("bot.token_validation_failed", error=str(exc))
        raise HTTPException(status_code=400, detail=f"Невалидный токен MAX: {exc}")


def _ensure_can_manage_bot(actor, bot: Bot) -> None:
    """tenant_admin своего тенанта или superadmin."""
    if actor.role == UserRole.superadmin:
        return
    if actor.role == UserRole.tenant_admin and bot.tenant_id == actor.tenant_id:
        return
    raise HTTPException(
        status_code=403,
        detail="Только tenant_admin своей организации или superadmin может управлять ботом",
    )


# ── /bots ────────────────────────────────────────────────────────────────


@router.get("/bots", response_model=list[BotOut])
async def list_bots(_: AdminDep, tenant: TenantDep, session: SessionDep):
    rows = (await session.execute(
        select(Bot).where(Bot.tenant_id == tenant.id).order_by(Bot.created_at.desc())
    )).scalars().all()
    return [BotOut.from_orm_row(b) for b in rows]


@router.post("/bots", response_model=BotOut, status_code=201)
async def create_bot(
    payload: BotCreate,
    request: Request,
    actor: TenantAdminDep,
    tenant: TenantDep,
    session: SessionDep,
):
    # 1) Лимит: считаем только не-disabled
    count_alive = (
        await session.execute(
            select(func.count(Bot.id)).where(
                Bot.tenant_id == tenant.id,
                Bot.status != BotStatus.disabled,
            )
        )
    ).scalar_one()
    if count_alive >= MAX_BOTS_PER_TENANT:
        raise HTTPException(
            status_code=409,
            detail=f"Достигнут лимит ботов на организацию ({MAX_BOTS_PER_TENANT}). "
                   f"Удалите неактивных или повысьте лимит.",
        )

    # 2) Валидация токена через get_me
    bot_ext_id, username, _first_name = await _validate_token_via_get_me(payload.token)

    # 2a) Проверка webhook-подписок: если есть — long-poll не будет работать
    subs = await _get_bot_subscriptions(payload.token)
    if subs:
        urls = ", ".join(s.url for s in subs)
        raise HTTPException(
            status_code=409,
            detail=(
                f"У этого бота установлено {len(subs)} webhook-подписк(и/ок): {urls}. "
                f"Платформа МАКС шлёт события на эти URL, наш long-poll работать не будет. "
                f"Удалите подписки в предыдущем сервисе перед подключением. "
                f"и попробуйте ещё раз. Если URL не нужен и нет доступа к старому сервису — "
                f"обратитесь к специалисту сопровождения для удаления через платформу."
            ),
        )

    # 3) Уникальность (messenger, bot_external_id)
    exists = (
        await session.execute(
            select(Bot).where(
                Bot.messenger == Messenger.max,
                Bot.bot_external_id == bot_ext_id,
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Бот с bot_external_id={bot_ext_id} уже зарегистрирован "
                   f"(имя «{exists.name}», организация {exists.tenant_id}). "
                   f"Если это тот же бот — используйте rotate-token.",
        )

    # 4) Шифруем и сохраняем
    bot = Bot(
        tenant_id=tenant.id,
        messenger=Messenger.max,
        type=payload.type,
        name=payload.name,
        username=username,
        bot_external_id=bot_ext_id,
        token_encrypted=encrypt(payload.token),
        status=BotStatus.active,
    )
    session.add(bot)
    await session.flush()

    await write_audit(
        session,
        tenant_id=tenant.id,
        actor_user_id=actor.user_id,
        action="bot.create",
        target_type="bot",
        target_id=str(bot.id),
        payload={
            "name": bot.name,
            "type": bot.type.value,
            "bot_external_id": bot_ext_id,
            "username": username,
        },
    )
    await session.commit()
    await session.refresh(bot)

    # Автостарт: поднимаем поллер нового бота сразу, без рестарта web.
    await _apply_bot_runtime(request, bot, payload.token)
    log.info(
        "bot.created",
        bot_id=str(bot.id), name=bot.name, bot_external_id=bot_ext_id,
        actor=str(actor.user_id) if actor.user_id else "admin_token",
    )
    return BotOut.from_orm_row(bot)


@router.put("/bots/{bot_id}", response_model=BotOut)
async def update_bot(
    bot_id: uuid.UUID,
    payload: BotUpdate,
    request: Request,
    actor: TenantAdminDep,
    session: SessionDep,
):
    bot = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    _ensure_can_manage_bot(actor, bot)

    changes: dict[str, object] = {}
    if payload.name is not None and payload.name != bot.name:
        changes["name"] = {"from": bot.name, "to": payload.name}
        bot.name = payload.name
    if payload.status is not None and payload.status != bot.status:
        # disabled через PUT тоже допускаем — это то же, что DELETE soft
        changes["status"] = {"from": bot.status.value, "to": payload.status.value}
        bot.status = payload.status

    # Поля личности: применяем только присланные (model_fields_set), пустую строку
    # трактуем как очистку в NULL. В аудит пишем факт изменения, не полный текст.
    personality_changed = False
    for fld in ("display_name", "description", "welcome_intro", "help_text"):
        if fld not in payload.model_fields_set:
            continue
        raw = getattr(payload, fld)
        new_val = raw.strip() if isinstance(raw, str) else raw
        new_val = new_val or None
        if new_val != getattr(bot, fld):
            changes[fld] = {"changed": True}
            setattr(bot, fld, new_val)
            personality_changed = True

    if not changes:
        return BotOut.from_orm_row(bot)

    await write_audit(
        session,
        tenant_id=bot.tenant_id,
        actor_user_id=actor.user_id,
        action="bot.update",
        target_type="bot",
        target_id=str(bot.id),
        payload={"changes": changes},
    )
    await session.commit()
    await session.refresh(bot)

    # Смена статуса (пауза/запуск/возврат/отключение) применяется к поллеру
    # на лету. Переименование рантайм не затрагивает.
    if "status" in changes:
        await _apply_bot_runtime(request, bot, None)
    # Личность бота адаптер читает из БД свежей (приветствие/помощь/имя), но
    # ИИ-контекст кэшируется — сбрасываем, чтобы новое имя/описание доехали до LLM.
    if personality_changed:
        from app.services.ai_service import invalidate_context
        invalidate_context(bot.tenant_id)
    log.info("bot.updated", bot_id=str(bot.id), changes=changes)
    return BotOut.from_orm_row(bot)


@router.post("/bots/{bot_id}/rotate-token", response_model=BotOut)
async def rotate_bot_token(
    bot_id: uuid.UUID,
    payload: BotTokenRotate,
    request: Request,
    actor: TenantAdminDep,
    session: SessionDep,
):
    bot = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    _ensure_can_manage_bot(actor, bot)

    # Валидация: новый токен должен быть от ТОГО ЖЕ бота в MAX
    new_ext_id, new_username, _first_name = await _validate_token_via_get_me(payload.token)
    if bot.bot_external_id is not None and new_ext_id != bot.bot_external_id:
        raise HTTPException(
            status_code=409,
            detail=f"Этот токен принадлежит другому боту (external_id={new_ext_id}, "
                   f"ожидали {bot.bot_external_id}). Если хотите подменить бота — "
                   f"создайте новую запись через POST /bots.",
        )

    # Та же проверка подписок, что и при создании — на новом токене они тоже
    # могут оказаться (старая интеграция бота где-то ещё активна).
    subs = await _get_bot_subscriptions(payload.token)
    if subs:
        urls = ", ".join(s.url for s in subs)
        raise HTTPException(
            status_code=409,
            detail=(
                f"У бота установлено {len(subs)} webhook-подписк(и/ок) на новом токене: {urls}. "
                f"Удалите подписки на стороне старой интеграции и повторите ротацию."
            ),
        )

    bot.token_encrypted = encrypt(payload.token)
    if new_username and new_username != bot.username:
        bot.username = new_username

    await write_audit(
        session,
        tenant_id=bot.tenant_id,
        actor_user_id=actor.user_id,
        action="bot.token_rotate",
        target_type="bot",
        target_id=str(bot.id),
        payload={"bot_external_id": new_ext_id, "username": new_username},
    )
    await session.commit()
    await session.refresh(bot)

    # Новый токен применяется к поллеру на лету (перезапуск адаптера), без рестарта web.
    await _apply_bot_runtime(request, bot, payload.token)
    log.info(
        "bot.token_rotated",
        bot_id=str(bot.id),
        actor=str(actor.user_id) if actor.user_id else "admin_token",
    )
    return BotOut.from_orm_row(bot)


@router.delete("/bots/{bot_id}", response_model=BotOut)
async def delete_bot(
    bot_id: uuid.UUID,
    request: Request,
    actor: TenantAdminDep,
    session: SessionDep,
    hard: bool = Query(False, description="Физическое удаление с каскадом (superadmin only)"),
):
    bot = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    _ensure_can_manage_bot(actor, bot)

    if hard:
        if actor.role != UserRole.superadmin:
            raise HTTPException(
                status_code=403,
                detail="Физическое удаление бота (hard=true) разрешено только superadmin",
            )
        await write_audit(
            session,
            tenant_id=bot.tenant_id,
            actor_user_id=actor.user_id,
            action="bot.hard_delete",
            target_type="bot",
            target_id=str(bot.id),
            payload={
                "name": bot.name,
                "bot_external_id": bot.bot_external_id,
                "username": bot.username,
                "cascade_warning": "chats/violations/mutes/whitelist удалены каскадом",
            },
        )
        await session.delete(bot)
        await session.commit()
        await _stop_bot_runtime(request, bot_id)
        log.warning(
            "bot.hard_deleted",
            bot_id=str(bot_id),
            actor=str(actor.user_id) if actor.user_id else "admin_token",
        )
        # 204 не отдаём — возвращаем фиктивный «уже-удалённый» Out для единого фронта
        return BotOut(
            id=bot_id, name="(удалён)", username=None, bot_external_id=None,
            messenger=Messenger.max, type=BotType.multipurpose,
            status=BotStatus.disabled, created_at=datetime.now(tz=timezone.utc),
            token_present=False,
        )

    # Soft-delete: status='disabled'
    if bot.status == BotStatus.disabled:
        return BotOut.from_orm_row(bot)

    prev_status = bot.status.value
    bot.status = BotStatus.disabled
    await write_audit(
        session,
        tenant_id=bot.tenant_id,
        actor_user_id=actor.user_id,
        action="bot.disable",
        target_type="bot",
        target_id=str(bot.id),
        payload={"prev_status": prev_status, "name": bot.name},
    )
    await session.commit()
    await session.refresh(bot)

    # Отключение снимает поллер бота на лету.
    await _apply_bot_runtime(request, bot, None)
    log.info("bot.soft_deleted", bot_id=str(bot.id), prev_status=prev_status)
    return BotOut.from_orm_row(bot)


# ── /bots/{id}/subscriptions — диагностика webhook-подписок ──────────────


@router.get("/bots/{bot_id}/subscriptions", response_model=BotSubscriptionsOut)
async def get_bot_subscriptions(
    bot_id: uuid.UUID,
    actor: TenantAdminDep,
    session: SessionDep,
):
    """Активные webhook-подписки бота в МАКС.

    Должно быть пусто. Если что-то есть — long-poll платформы конфликтует:
    события идут на сторонний URL, наш бот молчит. Снять подписку —
    `POST /bots/{id}/unsubscribe-webhook` (superadmin only).
    """
    bot = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")
    _ensure_can_manage_bot(actor, bot)

    if not bot.token_encrypted:
        raise HTTPException(
            status_code=409,
            detail="У бота не сохранён токен — нечем спросить подписки в МАКС.",
        )
    token = decrypt(bot.token_encrypted)
    subs = await _get_bot_subscriptions(token)
    return BotSubscriptionsOut(
        bot_id=bot.id,
        bot_external_id=bot.bot_external_id,
        subscriptions=subs,
        polling_conflict=len(subs) > 0,
    )


@router.post("/bots/{bot_id}/unsubscribe-webhook", response_model=BotSubscriptionsOut)
async def unsubscribe_bot_webhook(
    bot_id: uuid.UUID,
    payload: WebhookUnsubscribe,
    request: Request,
    actor: TenantAdminDep,
    session: SessionDep,
):
    """Снять webhook-подписку с бота в МАКС.

    Деструктивная операция: сторонний сервис, на который шли webhook'и,
    больше не получает события. Доступно только superadmin'у — это
    влияет на чужую интеграцию УК (даже если УК передала нам токен).
    После успешного снятия поллер бота перезапускается на лету, чтобы
    long-poll сразу начал получать события (без рестарта web).
    """
    if actor.role != UserRole.superadmin:
        raise HTTPException(
            status_code=403,
            detail="Снятие подписки доступно только superadmin (затрагивает сторонний сервис).",
        )

    bot = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot is None:
        raise HTTPException(status_code=404, detail="Bot not found")

    if not bot.token_encrypted:
        raise HTTPException(status_code=409, detail="У бота не сохранён токен.")

    token = decrypt(bot.token_encrypted)
    await _unsubscribe_webhook(token, payload.url)

    await write_audit(
        session,
        tenant_id=bot.tenant_id,
        actor_user_id=actor.user_id,
        action="bot.webhook_unsubscribe",
        target_type="bot",
        target_id=str(bot.id),
        payload={"url": payload.url, "bot_external_id": bot.bot_external_id},
    )
    await session.commit()
    await session.refresh(bot)
    # Перезапускаем поллер на лету — long-poll сразу подхватит освободившиеся события.
    await _apply_bot_runtime(request, bot, token)

    log.info(
        "bot.webhook_unsubscribed",
        bot_id=str(bot.id), url=payload.url,
        actor=str(actor.user_id) if actor.user_id else "admin_token",
    )
    # Возвращаем актуальный список подписок (после удаления)
    subs = await _get_bot_subscriptions(token)
    return BotSubscriptionsOut(
        bot_id=bot.id,
        bot_external_id=bot.bot_external_id,
        subscriptions=subs,
        polling_conflict=len(subs) > 0,
    )


# ── /chats ───────────────────────────────────────────────────────────────


@router.get("/chats", response_model=list[ChatOut])
async def list_chats(
    _: AdminDep,
    tenant: TenantDep,
    session: SessionDep,
    status_filter: str | None = Query(None, alias="status"),
    geo_city: str | None = Query(None),
    geo_municipality: str | None = Query(None),
    geo_district: str | None = Query(None),
    geo_uk_name: str | None = Query(None),
    title_query: str | None = Query(None),
    group_id: uuid.UUID | None = Query(None),
):
    from app.db.models.region import ChatGroupLink

    q = select(Chat).where(Chat.tenant_id == tenant.id)
    if status_filter:
        if status_filter not in ("pending", "active", "disabled"):
            raise HTTPException(status_code=400, detail="Invalid status filter")
        q = q.where(Chat.status == status_filter)
    if geo_city:
        q = q.where(Chat.geo_city == geo_city)
    if geo_municipality:
        q = q.where(Chat.geo_municipality == geo_municipality)
    if geo_district:
        q = q.where(Chat.geo_district == geo_district)
    if geo_uk_name:
        q = q.where(Chat.geo_uk_name == geo_uk_name)
    if title_query:
        q = q.where(Chat.title.ilike(f"%{title_query}%"))
    if group_id:
        q = q.where(
            Chat.id.in_(
                select(ChatGroupLink.chat_id).where(ChatGroupLink.group_id == group_id)
            )
        )
    rows = (await session.execute(q.order_by(Chat.created_at.desc()))).scalars().all()

    # group_ids по каждому чату одним запросом (не N+1)
    links = (await session.execute(
        select(ChatGroupLink.chat_id, ChatGroupLink.group_id).where(
            ChatGroupLink.chat_id.in_([c.id for c in rows]) if rows else False
        )
    )).all()
    groups_map: dict[uuid.UUID, list[uuid.UUID]] = {}
    for chat_id, gid in links:
        groups_map.setdefault(chat_id, []).append(gid)

    return [
        ChatOut(
            id=c.id, bot_id=c.bot_id, external_chat_id=c.external_chat_id,
            chat_type=c.chat_type, title=c.title, is_active=c.is_active,
            status=c.status, approved_by_user_id=c.approved_by_user_id,
            approved_at=c.approved_at, joined_at=c.joined_at,
            bot_has_admin_rights=c.bot_has_admin_rights,
            bot_rights_checked_at=c.bot_rights_checked_at,
            geo_city=c.geo_city, geo_municipality=c.geo_municipality,
            geo_district=c.geo_district, geo_address=c.geo_address,
            geo_uk_name=c.geo_uk_name,
            group_ids=groups_map.get(c.id, []),
        )
        for c in rows
    ]


# ── helpers ──────────────────────────────────────────────────────────────


async def _send_bot_text(
    session: SessionDep,
    *,
    bot_id: uuid.UUID,
    chat_id_ext: int,
    text: str,
    log_kind: str,
) -> None:
    """Отправить сообщение в чат от имени бота (одноразовый MAX-клиент).

    Не критично если упадёт — логируем warning и идём дальше. Сам approve
    или disable не должен откатываться из-за того, что доставка уведомления
    в MAX не получилась (сеть, права и т.п.).
    """
    bot_row = (
        await session.execute(select(Bot).where(Bot.id == bot_id))
    ).scalar_one_or_none()
    if bot_row is None or not bot_row.token_encrypted:
        log.warning("chat.notify.no_bot", bot_id=str(bot_id), kind=log_kind)
        return
    try:
        from app.services.max_factory import make_max_bot  # отложенный импорт — избегаем циклов
        token = decrypt(bot_row.token_encrypted)
        mb = make_max_bot(token)
        try:
            await mb.send_message(chat_id=chat_id_ext, text=text)
            log.info("chat.notify.sent", chat_id=chat_id_ext, kind=log_kind)
        finally:
            try:
                await mb.close_session()
            except Exception:
                pass
    except Exception as exc:
        log.warning(
            "chat.notify.failed",
            chat_id=chat_id_ext, kind=log_kind, error=str(exc),
        )


def _ensure_can_manage(actor, chat: Chat) -> None:
    """tenant_admin — только своего тенанта; superadmin — любого."""
    if actor.role == UserRole.superadmin:
        return
    if actor.role == UserRole.tenant_admin and chat.tenant_id == actor.tenant_id:
        return
    raise HTTPException(
        status_code=403,
        detail="Только tenant_admin своей организации или superadmin может управлять чатом",
    )


# ── /chats/{id}/check-bot-rights ─────────────────────────────────────────


@router.post("/chats/{chat_id}/check-bot-rights", response_model=ChatBotRightsOut)
async def check_chat_bot_rights(
    chat_id: uuid.UUID,
    actor: TenantAdminDep,
    session: SessionDep,
):
    """Спросить у МАКС, является ли наш бот админом в этом чате.

    Без прав модератора бот не сможет удалять сообщения нарушителей —
    модерация молча не работает. Результат сохраняется в `chats.bot_has_admin_rights`
    и в UI отображается значком; сводка по тенанту — на дашборде.

    Делается по требованию (нажатие кнопки в /chats). Автоматически результат
    также обновляется при добавлении бота в чат и при ответе бота на команду
    «проверь» в чате.
    """
    chat = (
        await session.execute(select(Chat).where(Chat.id == chat_id))
    ).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    _ensure_can_manage(actor, chat)

    if chat.chat_type == "dialog":
        raise HTTPException(
            status_code=400,
            detail="В личном диалоге бот всегда «админ» сам себе — проверка не нужна.",
        )

    bot = (
        await session.execute(select(Bot).where(Bot.id == chat.bot_id))
    ).scalar_one_or_none()
    if bot is None or not bot.token_encrypted:
        raise HTTPException(status_code=409, detail="У бота не сохранён токен.")

    token = decrypt(bot.token_encrypted)
    is_admin = await _check_bot_admin_via_maxapi(token, chat.external_chat_id)

    now = datetime.now(tz=timezone.utc)
    chat.bot_has_admin_rights = is_admin
    chat.bot_rights_checked_at = now
    await session.commit()

    log.info(
        "chat.bot_rights_checked",
        chat_id=str(chat.id),
        external_chat_id=chat.external_chat_id,
        is_admin=is_admin,
        actor=str(actor.user_id) if actor.user_id else "admin_token",
    )
    return ChatBotRightsOut(
        chat_id=chat.id,
        external_chat_id=chat.external_chat_id,
        bot_has_admin_rights=is_admin,
        bot_rights_checked_at=now,
    )


async def _check_bot_admin_via_maxapi(token: str, external_chat_id: int) -> bool:
    """get_me_from_chat + парсинг роли. False при ошибке/неизвестной форме."""
    try:
        from app.services.max_factory import make_max_bot
        mb = make_max_bot(token)
        try:
            me = await mb.get_me_from_chat(chat_id=external_chat_id)
        finally:
            try:
                await mb.close_session()
            except Exception:
                pass
        for attr in ("role", "permission", "permissions", "status"):
            val = getattr(me, attr, None)
            if val is None:
                continue
            s = str(val).lower()
            if "admin" in s or "owner" in s:
                return True
        for attr in ("is_admin", "is_owner"):
            if getattr(me, attr, None) is True:
                return True
        return False
    except Exception as exc:
        log.warning("chat.bot_rights_check_failed", chat_id=external_chat_id, error=str(exc))
        return False


# ── /chats/{id}/approve ──────────────────────────────────────────────────


@router.post("/chats/{chat_id}/approve", response_model=ChatOut)
async def approve_chat(
    chat_id: uuid.UUID,
    actor: TenantAdminDep,
    session: SessionDep,
):
    chat = (
        await session.execute(select(Chat).where(Chat.id == chat_id))
    ).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")

    _ensure_can_manage(actor, chat)

    # До commit: после него ORM-объект может быть expired.
    bot_id = chat.bot_id
    external_chat_id = chat.external_chat_id

    if chat.status == "active":
        # Идемпотентность: уже активен — возвращаем как есть, без audit и нотификации
        return chat

    prev_status = chat.status
    chat.status = "active"
    chat.approved_by_user_id = actor.user_id
    chat.approved_at = datetime.now(tz=timezone.utc)

    await write_audit(
        session,
        tenant_id=chat.tenant_id,
        actor_user_id=actor.user_id,
        action="chat.approve",
        target_type="chat",
        target_id=str(chat.id),
        payload={
            "external_chat_id": chat.external_chat_id,
            "title": chat.title,
            "prev_status": prev_status,
        },
    )
    await session.commit()
    await invalidate_route_cache(bot_id=bot_id, external_chat_id=external_chat_id)

    log.info(
        "chat.approved",
        chat_id=str(chat.id),
        external_chat_id=chat.external_chat_id,
        actor=str(actor.user_id) if actor.user_id else "admin_token",
        prev_status=prev_status,
    )

    # Уведомление в чат (best-effort)
    await _send_bot_text(
        session,
        bot_id=chat.bot_id,
        chat_id_ext=chat.external_chat_id,
        text=(
            "✅ Чат одобрен администратором УК. Я начал работать:\n"
            "• удаляю мат и оскорбления\n"
            "• отвечаю на запросы про аварийные службы\n"
            "• принимаю рассылки от УК\n\n"
            "Чтобы я мог удалять сообщения — дайте мне права администратора чата."
        ),
        log_kind="approve",
    )

    return chat


# ── /chats/{id}/disable ──────────────────────────────────────────────────


@router.post("/chats/{chat_id}/disable", response_model=ChatOut)
async def disable_chat(
    chat_id: uuid.UUID,
    actor: TenantAdminDep,
    session: SessionDep,
):
    chat = (
        await session.execute(select(Chat).where(Chat.id == chat_id))
    ).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")

    _ensure_can_manage(actor, chat)

    # До commit: после него ORM-объект может быть expired.
    bot_id = chat.bot_id
    external_chat_id = chat.external_chat_id

    if chat.status == "disabled":
        return chat

    prev_status = chat.status
    chat.status = "disabled"

    await write_audit(
        session,
        tenant_id=chat.tenant_id,
        actor_user_id=actor.user_id,
        action="chat.disable",
        target_type="chat",
        target_id=str(chat.id),
        payload={
            "external_chat_id": chat.external_chat_id,
            "title": chat.title,
            "prev_status": prev_status,
        },
    )
    await session.commit()
    await invalidate_route_cache(bot_id=bot_id, external_chat_id=external_chat_id)

    log.info(
        "chat.disabled",
        chat_id=str(chat.id),
        external_chat_id=chat.external_chat_id,
        actor=str(actor.user_id) if actor.user_id else "admin_token",
        prev_status=prev_status,
    )

    # Notify only if it was active — иначе незачем спамить
    if prev_status == "active":
        await _send_bot_text(
            session,
            bot_id=chat.bot_id,
            chat_id_ext=chat.external_chat_id,
            text=(
                "⏸ Чат отключён администратором УК. Я больше не модерирую сообщения "
                "и не отвечаю на запросы в этом чате."
            ),
            log_kind="disable",
        )

    return chat
