"""PoC модуля модерации.

Минимальный фильтр обсценной лексики поверх in-memory словаря из
`app/seed/profanity_ru.txt`. Используется напрямую из `MaxAdapter`
для одного конкретного тестового чата (см. `settings.moderation_chat_id`).

Это базовая реализация фильтра ненормативной лексики:
- нет БД, без `Violation` / `MuteState`;
- нет прогрессивной шкалы санкций — только удаление + предупреждение;
- нет whitelist, нет shadow mode, нет фишинг-фильтра.

Цель — нащупать на живом боте, что `delete_message` работает и как
выглядит UX модерации в реальной группе. Полный модуль будет
реализован после Alembic-миграций и доменной схемы.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

import structlog

log = structlog.get_logger()


# Нормализация leetspeak + визуальная замена латиницы на кириллицу.
# Расширяется по результатам пилота — известно много обходов в живой природе.
_LEET = str.maketrans({
    # Цифры → похожие буквы
    "0": "о", "1": "и", "3": "е", "4": "ч",
    "@": "а", "$": "с",
    # Ё / Й варианты
    "ё": "е",
    # Латиница, визуально похожая на кириллицу
    "y": "у", "x": "х", "p": "р", "c": "с", "b": "в",
    "a": "а", "o": "о", "e": "е", "h": "н", "k": "к",
    "t": "т", "m": "м", "n": "п", "u": "и", "i": "и",
    "r": "г",  # частый трюк в "rоссия"-стиле
})

_WORD_RE = re.compile(r"[А-Яа-яЁёA-Za-z0-9]+")


# URL/email/домены — выкусываем до любых проверок. Это не пользовательская речь,
# и они не должны ни триггерить bypass-детекцию (через `/`, `_`, `.` в адресе),
# ни попадать под leetspeak-нормализацию. Реальный FP, который это лечит:
# `https://b24-m0leg1.bitrix24.site/...` → squash + leet даёт `в2чмо…` → matched `чмо`.
_URL_RE = re.compile(
    r"(?ix)"
    r"  (?:https?://|ftps?://|www\.)\S+ "                              # явные URL
    r"| \b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b "                             # email
    r"| \b[\w-]+(?:\.[\w-]+)+\.(?:ru|com|net|org|io|site|tech|info|biz|me|app|dev|edu|gov|tv|cc|рф)(?:/\S*)? "  # многосоставные домены
    r"| \b[\w-]{2,}\.(?:ru|com|net|org|io|site|tech|info|biz|me|app|dev|edu|gov|tv|cc|рф)(?:/\S*)? ",          # короткие домены
    re.UNICODE,
)


def strip_urls(text: str) -> str:
    """Удаляет URL, домены и email из текста (заменяет пробелом)."""
    if not text:
        return ""
    return _URL_RE.sub(" ", text)


def normalize_text(text: str) -> str:
    """Приводит текст к виду «слова разделены пробелами».

    1. lowercase
    2. NFD → отбрасываем combining marks (диакритики)
    3. leetspeak / латиница → кириллица
    4. оставляем только [а-я0-9 ] (после маппинга латиницы её уже нет)
    5. сжимаем пробелы
    """
    if not text:
        return ""
    text = text.lower()
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(_LEET)
    text = re.sub(r"[^а-я0-9\s]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def squash_text(text: str) -> str:
    """Anti-bypass-вариант нормализации.

    Удаляет ВСЕ небуквенные/нецифровые символы (включая пробелы!) — чтобы
    поймать обходы вида `х-у-й`, `х*й`, `х.у.й`, `х_у_й`, «х у й». Также
    применяет leetspeak. Используется как ДОПОЛНИТЕЛЬНЫЙ путь матчинга.
    """
    if not text:
        return ""
    text = text.lower()
    text = unicodedata.normalize("NFD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(_LEET)
    return re.sub(r"[^а-я0-9]+", "", text)


_LET_CLS = r"[a-zA-Zа-яА-ЯёЁ0-9]"
# Класс для anti-bypass-детектора — только БУКВЫ (без цифр). Реальные обходы
# матерных слов делают между буквами («х-у-й», «п_и_з_д_а»). Цифры/слэши вокруг
# цифр — это нумерации (`79/пр`, `144/1`, `152-ФЗ`), а не обход. Эту разницу
# критически важно сохранить, иначе любой текст со ссылкой на приказ запускает
# squash-фазу и ловит ложные match'и (например `с указанием` → `суказанием` → «сука»).
_BYPASS_LET = r"[a-zA-Zа-яА-ЯёЁ]"
# «Жёсткие» разделители: почти не встречаются между буквами в обычной русской
# письменности. Одной пары `letter-hard-letter` уже достаточно для подозрения.
_HARD_SEPS = r"[_*+/\\^~&|]"
# «Мягкие» разделители: дефис и пунктуация — встречаются в нормальном тексте
# («что-то», «жилищно-коммунальный», «факт.Слов», «сверху.И»). Чтобы это был
# обход — нужно ≥2 последовательные пары подряд («х-у-й», «х.у.й», «п.и.з.д.а»).
_SOFT_SEPS = r"[\-.,;:!?]"
# Bypass-индикатор: ИЛИ одна жёсткая пара, ИЛИ две+ последовательные мягкие —
# по обе стороны разделителя ОБЯЗАТЕЛЬНО буква (не цифра).
_BYPASS_RE = re.compile(
    rf"(?:{_BYPASS_LET}{_HARD_SEPS}{_BYPASS_LET})"
    rf"|(?:(?:{_BYPASS_LET}{_SOFT_SEPS}){{2,}}{_BYPASS_LET})",
    re.UNICODE,
)


def _has_bypass_chars(text: str) -> bool:
    """True если в тексте есть anti-bypass-шаблон (обход типа «х-у-й», «х_у_й»).

    Не активируется на обычной пунктуации без пробелов («сверху.И»,
    «пропустило )Хотя») и на составных словах через дефис («что-то»,
    «жилищно-коммунальный»). Это решает FP, при котором squash склеивал
    соседние слова через границу пунктуации и находил совпадения корней
    на склейке (например `сверху.И там` → squash `сверхуитам` → matched `хуи`).
    """
    if not text:
        return False
    return bool(_BYPASS_RE.search(text))


class ProfanityFilter:
    """In-memory словарь + Aho-Corasick-подобный naive subsstring search.

    На пилоте словарь маленький (≤2000 слов), грубого `in`-поиска достаточно.
    Когда дойдём до прод-модуля — заменим на ahocorasick или `re` с
    скомпилированным альтернативом-паттерном.
    """

    def __init__(self, words: list[str]):
        cleaned = sorted({normalize_text(w) for w in words if w})
        # Минимум 3 символа, чтобы не цеплять «и», «о» и т.п.
        self._words: tuple[str, ...] = tuple(w for w in cleaned if len(w) >= 3)
        log.info("profanity.loaded", count=len(self._words))

    @classmethod
    def from_file(cls, path: str | Path) -> ProfanityFilter:
        p = Path(path)
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return cls([ln.strip() for ln in lines if ln.strip()])

    def find_matches(self, text: str, limit: int = 5) -> list[str]:
        """Возвращает до `limit` совпадений (нормализованных корней).

        Стратегия (после 2026-06-02):
        0. **Удаляем URL/email/домены** — они не речь, а артефакты сообщения.
           Лечит FP типа `b24-m0leg1` → leet+squash → `в2чмо…` → match `чмо`.
        1. **Prefix-match по словам** нормализованного текста: «хуйня» начинается
           с корня «хуй» → match; «плохо» НЕ начинается с «лох» → нет match.
        2. **Anti-bypass через squash — потокенно**: squash применяется только к
           тем whitespace-токенам, что сами содержат bypass-разделители
           (`х-у-й`, `х_у_й`, `х*у*й`). Глобальный squash всего текста НЕ делаем —
           иначе склейка соседних чистых слов даёт FP («сверху или» → «хуи»).
        """
        text = strip_urls(text)
        norm = normalize_text(text)
        squashed = squash_text(text)
        if not norm and not squashed:
            return []
        hits: list[str] = []
        seen: set[str] = set()

        # Phase 1: prefix-match по словам
        if norm:
            for tw in norm.split():
                if not tw:
                    continue
                for w in self._words:
                    if w in seen:
                        continue
                    if tw.startswith(w):
                        hits.append(w)
                        seen.add(w)
                        if len(hits) >= limit:
                            return hits

        # Phase 2: squash-substring — ПОТОКЕННО. Squash применяем только к тем
        # whitespace-токенам, которые сами содержат bypass-разделители («х-у-й»,
        # «х_у_й», «х/у/й»). Раньше squash склеивал ВЕСЬ текст (убирал пробелы) и
        # ловил корни на стыке соседних чистых слов — реальный FP: «сверху или» →
        # «сверхуили» → «хуи», «генеральному директору» → «муди». Один легитимный
        # жёсткий разделитель («жилое/нежилое», «и/или») запускал это на весь текст.
        for tok in text.split():
            if not _has_bypass_chars(tok):
                continue
            sq = squash_text(tok)
            if not sq:
                continue
            for w in self._words:
                if w in seen:
                    continue
                if w in sq:
                    hits.append(w)
                    seen.add(w)
                    if len(hits) >= limit:
                        return hits

        return hits

    @property
    def size(self) -> int:
        return len(self._words)
