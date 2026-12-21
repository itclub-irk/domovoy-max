"""Тесты карты экспорта тенанта (deploy/export_tenant.py).

Сверяют статические списки скрипта с Base.metadata:
- все таблицы с tenant_id экспортируются (и в списке нет лишних);
- таблицы без tenant_id покрыты правилами по родительскому FK;
- порядок выгрузки FK-безопасен для последующего импорта.

Без БД: проверяется только структура моделей и списки скрипта.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")

import app.db.models  # noqa: E402,F401  — регистрирует все таблицы в metadata
from app.db.base import Base  # noqa: E402

_EXPORT_PATH = Path(__file__).resolve().parents[3] / "deploy" / "export_tenant.py"
_spec = importlib.util.spec_from_file_location("export_tenant", _EXPORT_PATH)
export_tenant = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(export_tenant)

GLOBAL_TABLES = {"tenants"}


def _tables_with_tenant_id() -> set[str]:
    return {t.name for t in Base.metadata.tables.values() if "tenant_id" in t.c}


def _tables_without_tenant_id() -> set[str]:
    return {t.name for t in Base.metadata.tables.values() if "tenant_id" not in t.c} - GLOBAL_TABLES


def test_tenant_scoped_tables_match_models() -> None:
    assert _tables_with_tenant_id() == set(export_tenant.TABLES_TENANT_SCOPED)


def test_child_tables_covered_by_parent_fk() -> None:
    rules = {table: (fk_col, parent) for table, fk_col, parent in export_tenant.TABLES_BY_PARENT_FK}
    assert _tables_without_tenant_id() == set(rules)


def test_child_rules_reference_real_fk() -> None:
    for table, fk_col, parent in export_tenant.TABLES_BY_PARENT_FK:
        fks = {fk.parent.name: fk.column.table.name for fk in Base.metadata.tables[table].foreign_keys}
        assert fks.get(fk_col) == parent, f"{table}.{fk_col} не ссылается на {parent}"
        assert parent in export_tenant.TABLES_TENANT_SCOPED, f"родитель {parent} не экспортируется"


def test_export_order_is_fk_safe() -> None:
    order = list(export_tenant.TABLES_TENANT_SCOPED) + [
        table for table, _, _ in export_tenant.TABLES_BY_PARENT_FK
    ]
    assert len(order) == len(set(order)), "таблица выгружается дважды"

    pos = {name: i for i, name in enumerate(order)}
    pos.update({name: -1 for name in GLOBAL_TABLES})

    for name in order:
        for fk in Base.metadata.tables[name].foreign_keys:
            parent = fk.column.table.name
            if parent == name:
                continue
            assert parent in pos, f"{name} ссылается на неэкспортируемую таблицу {parent}"
            assert pos[parent] < pos[name], f"{name} выгружается раньше родителя {parent}"
