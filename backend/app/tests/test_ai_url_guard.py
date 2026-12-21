"""Тесты SSRF-гварда для адресов ИИ-сервиса (url_guard.py).

Гвард защищает `OLLAMA_BASE_URL` от перенаправления запросов бэкенда внутрь
контура: приватные адреса и короткие docker-имена разрешены только явным
белым списком `ALLOWED_AI_HOSTS`. Без БД и сети.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.url_guard import parse_allowed_hosts, validate_ai_base_url


# ── Разбор белого списка ─────────────────────────────────────────────────


def test_parse_allowed_hosts_normalizes_and_drops_empty():
    assert parse_allowed_hosts(" 10.0.0.1, Ollama ,,") == ("10.0.0.1", "ollama")
    assert parse_allowed_hosts(None) == ()
    assert parse_allowed_hosts(["A.example", " "]) == ("a.example",)


# ── Разрешённые адреса ───────────────────────────────────────────────────


def test_private_ip_allowed_by_whitelist():
    url = "http://10.77.0.10:11434"
    assert validate_ai_base_url(url, "10.77.0.10") == url


def test_docker_short_name_allowed_by_whitelist():
    url = "http://ollama:11434"
    assert validate_ai_base_url(url, "10.77.0.10,ollama") == url


def test_public_https_allowed_without_whitelist():
    url = "https://ai.example.com/v1"
    assert validate_ai_base_url(url, "") == url


def test_global_ip_allowed_without_whitelist():
    url = "http://8.8.8.8:11434"
    assert validate_ai_base_url(url, None) == url


def test_metadata_ip_allowed_if_explicitly_whitelisted():
    # defense-in-depth: оператор может осознанно разрешить адрес;
    # по умолчанию (см. ниже) он закрыт.
    url = "http://169.254.169.254"
    assert validate_ai_base_url(url, "169.254.169.254") == url


# ── Запрещённые адреса ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434",
        "http://localhost:11434",
        "http://169.254.169.254/latest/meta-data",
        "http://192.168.1.10:11434",
        "http://172.16.0.5:11434",
        "http://[::1]:11434",
        "http://[::ffff:127.0.0.1]:11434",
    ],
)
def test_internal_hosts_rejected_without_whitelist(url: str):
    with pytest.raises(ValueError, match="ALLOWED_AI_HOSTS|локальный"):
        validate_ai_base_url(url, "")


@pytest.mark.parametrize("url", ["http://2130706433/", "http://0x7f.1/", "http://017700000001/"])
def test_nonstandard_ip_notation_rejected(url: str):
    with pytest.raises(ValueError):
        validate_ai_base_url(url, "")


def test_short_name_rejected_without_whitelist():
    with pytest.raises(ValueError, match="ALLOWED_AI_HOSTS"):
        validate_ai_base_url("http://ollama:11434", "")


# ── Структурная валидация URL ────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "ftp://10.77.0.10:11434",
        "file:///etc/passwd",
        "10.77.0.10:11434",
        "http://user:pass@10.77.0.10:11434",
        "http://10.77.0.10:99999",
        "http://10.77.0.10:11434?x=1",
        "http://10.77.0.10:11434#frag",
        "http://",
    ],
)
def test_malformed_urls_rejected(url: str):
    with pytest.raises(ValueError):
        validate_ai_base_url(url, "10.77.0.10")


def test_empty_url_rejected():
    with pytest.raises(ValueError):
        validate_ai_base_url("   ", "")


# ── Интеграция с Settings (fail-fast на старте) ──────────────────────────


def test_default_settings_are_valid():
    s = Settings(_env_file=None)
    assert s.ollama_base_url == "http://ollama:11434"
    assert "ollama" in parse_allowed_hosts(s.allowed_ai_hosts)


def test_settings_reject_private_url_outside_whitelist():
    with pytest.raises(ValidationError, match="ALLOWED_AI_HOSTS"):
        Settings(
            _env_file=None,
            ollama_base_url="http://192.168.1.10:11434",
            allowed_ai_hosts="orbstack.orb.local",
        )


def test_settings_reject_bad_scheme():
    with pytest.raises(ValidationError, match="http/https"):
        Settings(_env_file=None, ollama_base_url="ftp://ai.example.com")
