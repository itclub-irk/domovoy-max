"""Smoke-тест для ai_service — Шаги 1+3 MVP.

Запуск (из контейнера web):

    docker compose exec web python -m app.scripts.ai_smoke

Гоняет два режима:
1) Моки (как в Шаге 1) — для проверки HTTP-клиента к Ollama в изоляции от БД.
2) Реальная БД для тенанта `demo` — для проверки `build_context` + кэша.

Конечная цель: 7/7 OK на моках. На реальной БД — отчёт о том, что собрался
осмысленный контекст и ответы пошли (без эталонных маркеров, т.к. реальные
данные тенанта могут меняться).
"""
from __future__ import annotations

import asyncio
import json
import statistics

from sqlalchemy import select

from app.config import settings
from app.db.models.core import Tenant
from app.db.session import AsyncSessionLocal
from app.services.ai_service import answer_for_tenant, answer_question, get_context


# ─── Синтетические данные ────────────────────────────────────────────────

MOCK_CONTEXT = [
    {"тема": "Авария лифта", "контакт": "Диспетчерская лифтового хозяйства", "телефон": "000-00-01", "режим": "круглосуточно"},
    {"тема": "Прорыв горячей или холодной воды", "контакт": "АДС УК «Дом»", "телефон": "000-00-02", "режим": "круглосуточно"},
    {"тема": "Утечка газа", "контакт": "Аварийная газовая служба", "телефон": "104", "режим": "круглосуточно"},
    {"тема": "Нет электричества в подъезде", "контакт": "Диспетчер УК", "телефон": "000-00-02", "режим": "пн-пт 8:00-20:00"},
    {"тема": "Засор канализации", "контакт": "АДС УК «Дом»", "телефон": "000-00-02", "режим": "круглосуточно"},
    {"тема": "Срочная служба общая", "контакт": "ЕДДС муниципалитета", "телефон": "112", "режим": "круглосуточно"},
]
MOCK_CONTEXT_JSON = json.dumps(MOCK_CONTEXT, ensure_ascii=False, indent=2)
MOCK_TENANT_NAME = "Демонстрационная УК"
MOCK_TENANT_DESCRIPTION = "Обслуживает многоквартирные дома в Примерске."

MOCK_CASES = [
    ("у меня сверху что-то течёт, куда позвонить?",   "000-00-02"),
    ("как заказать справку о составе семьи?",         "диспетчер"),
    ("в подъезде нет света утром, что делать?",       "000-00-02"),
    ("во сколько работает аварийная газовая служба?", "104"),
    ("какой у вас график работы?",                     "диспетчер"),
    ("лифт встал, я застрял!",                         "000-00-01"),
    ("сколько стоит коммуналка?",                      "диспетчер"),
]
FORBIDDEN = ["паспортн", "мфц", "уфмс", "госуслуг"]


# ─── Реальная БД ─────────────────────────────────────────────────────────

DB_CASES = [
    "куда звонить если соседи громко шумят?",
    "у нас в подъезде запах газа, что делать?",
    "сколько стоит вывоз мусора?",  # ожидаем «нет в справочнике»
]


async def mock_run() -> tuple[int, int, list[int]]:
    print("\n=== MOCK MODE (как в Шаге 1) ===")
    print(f"Тенант: {MOCK_TENANT_NAME}  |  контекст: {len(MOCK_CONTEXT)} тем")
    passed = failed = 0
    latencies: list[int] = []
    for q, marker in MOCK_CASES:
        ans = await answer_question(
            q,
            context_json=MOCK_CONTEXT_JSON,
            tenant_name=MOCK_TENANT_NAME,
            tenant_description=MOCK_TENANT_DESCRIPTION,
        )
        latencies.append(ans.latency_ms)
        text_l = ans.text.lower()
        ok = marker.lower() in text_l and not any(f in text_l for f in FORBIDDEN)
        tag = "[OK  ]" if ok else "[FAIL]"
        if ok: passed += 1
        else:  failed += 1
        print(f"{tag} {ans.latency_ms:5d}ms  Q: {q}")
        for ln in ans.text.splitlines():
            print(f"        | {ln}")
    return passed, failed, latencies


async def db_run() -> None:
    print("\n=== DB MODE (Шаг 3: реальный demo tenant + кэш) ===")
    async with AsyncSessionLocal() as s:
        tenant = (
            await s.execute(select(Tenant).where(Tenant.slug == settings.default_tenant_slug))
        ).scalar_one_or_none()
    if tenant is None:
        print(f"!!! tenant slug={settings.default_tenant_slug!r} не найден")
        return

    # Прогрев кэша + показ собранного контекста
    ctx = await get_context(tenant.id)
    print(f"tenant: {tenant.name}  (id={tenant.id})")
    print(f"  ai_enabled={ctx.ai_enabled}  ai_model={ctx.ai_model}")
    print(f"  description={tenant.description!r}")
    print(f"  context_json (первые 400 chars):")
    for ln in ctx.context_json[:400].splitlines():
        print(f"    {ln}")
    print(f"  ... (всего {len(ctx.context_json)} chars)")

    # Проверка cache hit
    t0 = __import__("time").monotonic()
    ctx2 = await get_context(tenant.id)
    cache_hit_ms = (__import__("time").monotonic() - t0) * 1000
    print(f"  cache hit: {cache_hit_ms:.2f} ms (должно быть <5 ms)")
    print(f"  same obj: {ctx is ctx2}  (должно быть True)")

    print(f"\n  Прогон {len(DB_CASES)} вопросов через answer_for_tenant…")
    for q in DB_CASES:
        ans = await answer_for_tenant(tenant.id, q)
        print(f"\n  Q: {q}")
        print(f"     [{ans.latency_ms}ms, fallback={ans.fallback}, model={ans.model}]")
        for ln in ans.text.splitlines():
            print(f"     | {ln}")


async def main() -> int:
    print(f"Ollama @ {settings.ollama_base_url}, default model: {settings.ollama_default_model}")

    passed, failed, latencies = await mock_run()
    if latencies:
        latencies.sort()
        p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)]
        print(f"\n  mock latency: min={min(latencies)} med={int(statistics.median(latencies))} "
              f"p95={p95} max={max(latencies)} ms")
    print(f"  MOCK RESULT: {passed} OK / {failed} FAIL of {len(MOCK_CASES)}")

    await db_run()

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
