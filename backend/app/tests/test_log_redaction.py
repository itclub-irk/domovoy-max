"""Тесты маскирования ПДн в stdout-логах.

Проверяем:
- `redact_text` отдаёт только длину и стабильный короткий sha256, исходного
  текста в отпечатке нет; preview по умолчанию выключен;
- `redact_name` сворачивает ФИО до первой буквы, служебный дефолт не трогает;
- `redact_phone` оставляет последние 4 цифры;
- `sanitize_event_payload` сводит dump события MAX к белому списку полей,
  понимает вложенную (MessageCreated) и плоскую (user_added) структуру.
"""

from __future__ import annotations

import pytest

pytest.importorskip("sqlalchemy")

from app.services.log_redact import (  # noqa: E402
    redact_name,
    redact_phone,
    redact_text,
    sanitize_event_payload,
)


# ── redact_text ──────────────────────────────────────────────────────────


def test_redact_text_keeps_len_and_stable_hash():
    first = redact_text("Мама мыла раму")
    second = redact_text("Мама мыла раму")

    assert first == second
    assert first["len"] == len("Мама мыла раму")
    assert len(first["sha256"]) == 16
    assert int(first["sha256"], 16) >= 0


def test_redact_text_differs_for_different_texts():
    assert redact_text("текст один")["sha256"] != redact_text("текст два")["sha256"]


def test_redact_text_hides_source_and_preview_by_default():
    payload = redact_text("Секретный пользовательский текст")

    assert "preview" not in payload
    assert "Секретный" not in repr(payload)


def test_redact_text_preview_opt_in():
    payload = redact_text("x" * 40, preview=True, preview_len=5)

    assert payload["preview"] == "xxxxx"
    assert payload["len"] == 40


def test_redact_text_none():
    assert redact_text(None) is None


# ── redact_name ──────────────────────────────────────────────────────────


def test_redact_name_shortens_fio():
    assert redact_name("Иванов Иван Иванович") == "И***"


def test_redact_name_keeps_service_default():
    assert redact_name("пользователь") == "пользователь"


def test_redact_name_empty_and_none():
    assert redact_name(None) is None
    assert redact_name("   ") is None


# ── redact_phone ─────────────────────────────────────────────────────────


def test_redact_phone_keeps_last_four_digits():
    assert redact_phone("+7 (000) 123-45-67") == "***4567"


def test_redact_phone_no_digits():
    assert redact_phone("нет номера") == "***"
    assert redact_phone(None) is None


# ── sanitize_event_payload ───────────────────────────────────────────────


def test_sanitize_message_created_whitelist():
    event = {
        "update_type": "message_created",
        "timestamp": 1730000000,
        "user_locale": "ru",
        "message": {
            "sender": {
                "user_id": 100500,
                "name": "Иванов Иван",
                "username": "ivanov",
                "is_bot": False,
            },
            "recipient": {"chat_id": -700123, "chat_type": "chat"},
            "body": {
                "mid": "mid-1",
                "text": "Оплатите 5000 рублей на карту 2202 2000 0000 0000",
            },
            "chat": {"chat_id": -700123},
            "link": {"type": "forward"},
            "stat": {"views": 1},
        },
        "attachments": [{"type": "image"}],
        "markup": [{"type": "strong"}],
    }

    out = sanitize_event_payload(event)

    assert out["update_type"] == "message_created"
    assert out["chat_id"] == -700123
    assert out["chat_type"] == "chat"
    assert out["user_id"] == 100500
    assert out["is_bot"] is False
    assert out["mid"] == "mid-1"
    assert out["timestamp"] == 1730000000
    assert out["user_locale"] == "ru"
    assert out["text"]["len"] == len(event["message"]["body"]["text"])

    dumped = repr(out)
    for leaked in (
        "Иванов",
        "ivanov",
        "2202",
        "attachments",
        "markup",
        "Оплатите",
    ):
        assert leaked not in dumped


def test_sanitize_flat_user_added():
    event = {
        "update_type": "user_added",
        "user": {"user_id": 42, "name": "Петров Пётр", "is_bot": False},
        "chat": {"chat_id": -55, "chat_type": "chat"},
        "user_id": 42,
        "chat_id": -55,
    }

    out = sanitize_event_payload(event)

    assert out == {
        "update_type": "user_added",
        "chat_id": -55,
        "chat_type": "chat",
        "user_id": 42,
        "is_bot": False,
    }


def test_sanitize_empty_fields_dropped():
    out = sanitize_event_payload({"update_type": "bot_started"})

    assert out == {"update_type": "bot_started"}


def test_sanitize_non_dict():
    assert sanitize_event_payload("raw text") == {"payload_type": "str"}
