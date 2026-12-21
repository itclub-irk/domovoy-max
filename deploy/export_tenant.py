#!/usr/bin/env python3
"""export_tenant.py — экспорт одного тенанта в SQL-файл для переноса
on-premise (передача пилотных данных заказчику).

Использование (из контейнера web или хоста с доступом к БД):

    python deploy/export_tenant.py \
        --dsn "postgresql://chatbot:PASS@localhost:5432/chatbot_max" \
        --tenant-slug example-tenant \
        --out tenant_example-tenant_$(date +%Y%m%d).sql

Порядок таблиц — FK-безопасный (родители раньше детей). Доменные таблицы
с колонкой tenant_id фильтруются по ней; tenants экспортируется по id.
Дочерние таблицы без tenant_id (chat_group_link, emergency_trigger,
broadcast_attachment, broadcast_delivery) выгружаются по FK от родителей
тенанта — см. TABLES_BY_PARENT_FK. Глобальных таблиц, кроме tenants, нет.

Восстановление: на чистой БД после `alembic upgrade head` выполнить
`psql -f <file>.sql`. UUID первичные ключи → коллизий существующих id нет.

ВНИМАНИЕ: токены ботов экспортируются зашифрованными (Fernet) — на новом
контуре они бесполезны. После импорта заказчик должен переввести токены
ботов через UI (rotate-token) со СВОИМ PLATFORM_FERNET_KEY. Пароли
пользователей (bcrypt) переносятся как есть.
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import date, datetime

import psycopg

# FK-безопасный порядок: родители раньше детей.
# Проверяется тестом app/tests/test_export_tenant.py по Base.metadata.
TABLES_TENANT_SCOPED = [
    "users",
    "uk_representative",
    "bots",
    "chats",
    "join_request",
    "moderation_policy",
    "profanity_dict",
    "phishing_pattern",
    "whitelist",
    "violation",
    "mute_state",
    "unblock_request",
    "chat_group",
    "emergency_contact",
    "emergency_topic",
    "emergency_trigger_log",
    "broadcast",
    "faq_entries",
    "ai_log",
    "regional_whitelist",
    "join_blacklist",
    "join_spam_incident",
    "audit_log",
    "stats_daily",
]

# Дочерние таблицы без tenant_id: (таблица, FK-колонка, таблица-родитель).
# Выгружаются по родителю тенанта; идут после TABLES_TENANT_SCOPED.
TABLES_BY_PARENT_FK = [
    # chat_id ведёт уникальный индекс (chat_id, group_id); оба FK NOT NULL,
    # поэтому фильтра по чатам тенанта достаточно — чат и группа одного тенанта.
    ("chat_group_link", "chat_id", "chats"),
    ("emergency_trigger", "topic_id", "emergency_topic"),
    ("broadcast_attachment", "broadcast_id", "broadcast"),
    ("broadcast_delivery", "broadcast_id", "broadcast"),
]


def quote(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, uuid.UUID):
        return f"'{v}'"
    if isinstance(v, (datetime, date)):
        return f"'{v.isoformat()}'"
    if isinstance(v, (dict, list)):
        return "'" + json.dumps(v, ensure_ascii=False).replace("'", "''") + "'"
    return "'" + str(v).replace("'", "''") + "'"


def dump_table(lines: list[str], cur, table: str, where: str, tenant_id) -> None:
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = %s ORDER BY ordinal_position",
        (table,),
    )
    cols = [r[0] for r in cur.fetchall()]
    cur.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE {where}", (tenant_id,))
    rows = cur.fetchall()
    if not rows:
        return
    lines.append(f"-- {table}: {len(rows)} строк")
    for r in rows:
        lines.append(
            f"INSERT INTO {table} ({', '.join(cols)}) "
            f"VALUES ({', '.join(quote(v) for v in r)});"
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", required=True, help="DSN исходной БД (postgresql://...)")
    ap.add_argument("--tenant-slug", required=True)
    ap.add_argument("--out", required=True, help="путь к SQL-файлу результата")
    args = ap.parse_args()

    with psycopg.connect(args.dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM tenants WHERE slug = %s", (args.tenant_slug,))
            row = cur.fetchone()
            if row is None:
                raise SystemExit(f"Тенант '{args.tenant_slug}' не найден")
            tenant_id, tenant_name = row
            lines: list[str] = [
                f"-- Экспорт тенанта '{args.tenant_slug}' ({tenant_name}) id={tenant_id}",
                "-- Сгенерировано deploy/export_tenant.py",
                "BEGIN;",
                "",
            ]
            cols = ["id", "slug", "name", "timezone", "description",
                    "welcome_intro", "help_text", "settings", "created_at"]
            cur.execute(
                f"SELECT {', '.join(cols)} FROM tenants WHERE id = %s", (tenant_id,)
            )
            t = cur.fetchone()
            lines.append(
                f"INSERT INTO tenants ({', '.join(cols)}) VALUES ({', '.join(quote(v) for v in t)});"
            )

            for table in TABLES_TENANT_SCOPED:
                dump_table(lines, cur, table, "tenant_id = %s", tenant_id)

            for table, fk_col, parent in TABLES_BY_PARENT_FK:
                where = f"{fk_col} IN (SELECT id FROM {parent} WHERE tenant_id = %s)"
                dump_table(lines, cur, table, where, tenant_id)

            lines.append("COMMIT;")

    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"OK: тенант '{args.tenant_slug}' экспортирован → {args.out} ({len(lines)} строк)")


if __name__ == "__main__":
    main()
