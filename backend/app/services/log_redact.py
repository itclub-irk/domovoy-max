"""Маскирование персональных данных в stdout-логах.

stdout (structlog JSON) уходит в docker/journald и не покрыт ретенцией,
поэтому тексты сообщений, ФИО и телефоны туда попадать не должны.

Правила:
- ``redact_text`` — тексты сообщений и свободные фразы заменяются отпечатком
  ``{"len": N, "sha256": <16 hex>}``: длину и стабильный хеш достаточно для
  отладки и корреляции, восстановить содержимое нельзя. ``preview`` доступен
  параметром, но по умолчанию выключен — превью всё ещё является фрагментом
  пользовательского текста.
- ``redact_name`` — ФИО сворачивается до первой буквы: ``"Иванов Иван"`` →
  ``"И***"``. Служебный дефолт ``"пользователь"`` не искажается.
- ``redact_phone`` — от телефона остаются только последние 4 цифры.
- ``sanitize_event_payload`` — дамп события MAX сводится к белому списку
  полей (``update_type``, ``chat_id``, ``chat_type``, ``user_id``, ``is_bot``,
  ``mid``, ``timestamp``, ``text``). Вложения, разметка, ФИО, username и
  прочие свободные поля отбрасываются.

Модуль намеренно без зависимостей от приложения, чтобы его можно было
переиспользовать в любом логгере.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

_HASH_LEN = 16
_PREVIEW_LEN = 30
DEFAULT_SENDER_NAME = "пользователь"


def _sha256_short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:_HASH_LEN]


def redact_text(
    text: Any,
    *,
    preview: bool = False,
    preview_len: int = _PREVIEW_LEN,
) -> dict[str, Any] | None:
    """Отпечаток текста для лога. ``None`` — текста не было."""
    if text is None:
        return None
    value = str(text)
    out: dict[str, Any] = {"len": len(value), "sha256": _sha256_short(value)}
    if preview and value:
        out["preview"] = value[:preview_len]
    return out


def redact_name(name: Any) -> str | None:
    """ФИО/имя → первая буква + ``***``."""
    if name is None:
        return None
    value = str(name).strip()
    if not value:
        return None
    if value == DEFAULT_SENDER_NAME:
        return value
    return f"{value[0]}***"


def redact_phone(value: Any) -> str | None:
    """Телефон → ``***`` + последние 4 цифры."""
    if value is None:
        return None
    digits = re.sub(r"\D", "", str(value))
    if not digits:
        return "***"
    return f"***{digits[-4:]}"


def _pick(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return None


def _first_dict(*candidates: Any) -> dict[str, Any]:
    for item in candidates:
        if isinstance(item, dict):
            return item
    return {}


def sanitize_event_payload(payload: Any) -> dict[str, Any]:
    """Свести dump события MAX к белому списку полей без ПДн."""
    if not isinstance(payload, dict):
        return {"payload_type": type(payload).__name__}

    message = _first_dict(payload.get("message"))
    recipient = _first_dict(message.get("recipient"), payload.get("recipient"))
    sender = _first_dict(
        message.get("sender"), payload.get("sender"), payload.get("user")
    )
    body = _first_dict(message.get("body"), payload.get("body"))
    chat = _first_dict(message.get("chat"), payload.get("chat"))

    out: dict[str, Any] = {}

    def put(key: str, value: Any) -> None:
        if value is not None and value != "":
            out[key] = value

    put("update_type", payload.get("update_type") or payload.get("type"))
    put("user_locale", payload.get("user_locale"))

    chat_id = (
        _pick(recipient, "chat_id")
        or _pick(chat, "chat_id")
        or payload.get("chat_id")
    )
    put("chat_id", chat_id)
    put(
        "chat_type",
        _pick(recipient, "chat_type")
        or _pick(chat, "chat_type")
        or payload.get("chat_type"),
    )

    user_id = _pick(sender, "user_id")
    if user_id is None:
        user_id = _pick(recipient, "user_id") or payload.get("user_id")
    put("user_id", user_id)
    put("is_bot", _pick(sender, "is_bot"))

    put("mid", _pick(body, "mid") or payload.get("mid"))
    put(
        "timestamp",
        _pick(message, "timestamp") or payload.get("timestamp"),
    )

    text = _pick(body, "text")
    if text is None:
        text = payload.get("text")
    redacted = redact_text(text)
    if redacted is not None:
        out["text"] = redacted

    return out
