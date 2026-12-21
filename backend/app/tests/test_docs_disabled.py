"""Прод-профиль: Swagger/ReDoc закрыты по умолчанию, схема остаётся.

`/openapi.json` доступен для smoke-проверок и генерации SDK. Второй контур
закрытия интерактивной документации — nginx.
"""

from __future__ import annotations

from app.config import Settings
from app.main import app


def test_docs_and_redoc_disabled_by_default() -> None:
    assert app.docs_url is None
    assert app.redoc_url is None


def test_openapi_schema_stays_available() -> None:
    assert app.openapi_url == "/openapi.json"
    paths = set(app.openapi()["paths"]) | {app.openapi_url}
    assert "/openapi.json" in paths
    assert "/docs" not in paths
    assert "/redoc" not in paths


def test_docs_enabled_flag_defaults_to_false() -> None:
    assert Settings(_env_file=None).docs_enabled is False


def test_docs_enabled_flag_can_be_set_explicitly() -> None:
    assert Settings(_env_file=None, docs_enabled=True).docs_enabled is True
