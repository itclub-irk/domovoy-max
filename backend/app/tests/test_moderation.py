"""Регрессионные тесты фильтра мата (`find_matches`).

Чистый текст с «жилое/нежилое» и склейками обычных слов не должен считаться
матом. Anti-bypass squash применяется потокенно — только к словам с разделителями.

Тест проверяет и `ProfanityFilter`, и `DbModerationService.find_matches`
на одном seed-словаре.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import app as app_pkg
from app.moderation import ProfanityFilter, normalize_text

SEED = Path(app_pkg.__file__).parent / "seed" / "profanity_ru.txt"


def _db_service():
    """Импорт боевого сервиса тянет async-engine (asyncpg). Локально без БД-драйвера
    пропускаем — в контейнере бэкенда эти кейсы отрабатывают полностью."""
    pytest.importorskip("asyncpg")
    from app.services.moderation_db import DbModerationService

    return DbModerationService()

# Синтетический анонс с проблемными сочетаниями «сверху или», «жилое/нежилое»
# и «генеральному директору».
UK_ANNOUNCEMENT = (
    "Уважаемые жители!\n"
    "Свяжитесь с аварийно-диспетчерской службой по номеру из карточки вашей УК, если:\n"
    "вас топит квартира сверху, или авария в вашей квартире; сломана входная дверь в "
    "подъезд, не горит лампочка в местах общего пользования; нужна опломбировка счетчиков; "
    "отключены стояки водоснабжения; требуются сантехнические или электромонтажные работы.\n"
    "Обратитесь к специалисту по работе с населением, если:\n"
    "вы продали или купили жилое/нежилое помещение; требуется договор управления; "
    "планируется общее собрание собственников.\n"
    "Для записи на прием к генеральному директору используйте контакты на сайте вашей УК."
)


@pytest.fixture(scope="module")
def pf() -> ProfanityFilter:
    return ProfanityFilter.from_file(SEED)


@pytest.fixture(scope="module")
def db_words() -> tuple[str, ...]:
    # Тот же нормализованный словарь, что грузит боевой сервис из БД.
    lines = SEED.read_text(encoding="utf-8", errors="replace").splitlines()
    cleaned = sorted({normalize_text(ln.strip()) for ln in lines if ln.strip()})
    return tuple(w for w in cleaned if len(w) >= 3)


# ── Чистый текст: НЕ должно быть срабатываний ─────────────────────────────

CLEAN = [
    UK_ANNOUNCEMENT,                       # главный регресс — было ['муди','хуи']
    "продали жилое/нежилое помещение",     # жёсткий «/» между букв — легитимно
    "да/нет и/или вкл/выкл",               # частые слэши в обычном тексте
    "квартира сверху или авария",          # склейка → «хуи» (была)
    "запись к генеральному директору",     # склейка → «муди» (была)
    "плохо и хорошо, всё в порядке",       # substring-FP guard («лох» в «плохо»)
]


@pytest.mark.parametrize("text", CLEAN)
def test_clean_text_no_match(pf: ProfanityFilter, text: str) -> None:
    assert pf.find_matches(text) == []


@pytest.mark.parametrize("text", CLEAN)
def test_clean_text_no_match_db(db_words: tuple[str, ...], text: str) -> None:
    svc = _db_service()
    assert svc.find_matches(text, db_words) == []


# ── Реальный мат и обходы: срабатывание ДОЛЖНО сохраниться ─────────────────

DIRTY = [
    "иди на хуй отсюда",   # прямой мат (Phase 1 prefix)
    "ты х-у-й полный",     # обход дефисами
    "это п_и_з_д_а",       # обход подчёркиваниями (hard sep)
    "х/у/й тебе",          # обход слэшами (hard sep — тот же класс, что «жилое/нежилое»)
    "х*у*й",               # обход звёздочками
]


@pytest.mark.parametrize("text", DIRTY)
def test_bypass_still_caught(pf: ProfanityFilter, text: str) -> None:
    assert pf.find_matches(text), f"обход должен ловиться: {text!r}"


@pytest.mark.parametrize("text", DIRTY)
def test_bypass_still_caught_db(db_words: tuple[str, ...], text: str) -> None:
    svc = _db_service()
    assert svc.find_matches(text, db_words), f"обход должен ловиться (db): {text!r}"


def test_poc_and_db_agree_on_announcement(
    pf: ProfanityFilter, db_words: tuple[str, ...]
) -> None:
    """Дублированная логика двух путей не должна расходиться."""
    svc = _db_service()
    assert pf.find_matches(UK_ANNOUNCEMENT) == svc.find_matches(UK_ANNOUNCEMENT, db_words)
