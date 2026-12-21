"""PoC модуля справочника экстренных служб.

Грузит темы и контакты из YAML seed, матчит входящие сообщения по триггерам
(substring), рендерит шаблон с подстановкой `{contact:CODE}`, антиспамит
через Redis cooldown. Используется напрямую из `MaxAdapter`.

Это базовая реализация справочника экстренных служб:
- темы/контакты live-edit нет (только через перезапуск с YAML);
- match_mode только substring, lemma/fuzzy пока не используем;
- time_window можно отключать в YAML (null) — для удобства тестирования на пилоте;
- идемпотентность через Redis cooldown, без таблицы `TriggerLog` в БД.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import time as time_t
from pathlib import Path

import structlog
import yaml

log = structlog.get_logger()


_PLACEHOLDER_RE = re.compile(r"\{contact:([\w.]+)\}")


@dataclass(frozen=True)
class Contact:
    code: str
    name: str
    phone: str
    active: bool

    def render(self, field_name: str = "phone") -> str | None:
        if not self.active:
            return None
        return getattr(self, field_name, None)


@dataclass(frozen=True)
class Trigger:
    phrase: str
    match_mode: str = "substring"


@dataclass
class Topic:
    name: str
    response_template: str
    priority: int = 100
    cooldown_seconds: int = 600
    time_window: tuple[time_t, time_t] | None = None
    triggers: list[Trigger] = field(default_factory=list)

    def in_window(self, local_time: time_t) -> bool:
        if self.time_window is None:
            return True
        start, end = self.time_window
        if start <= end:
            return start <= local_time <= end
        # окно с переходом через полночь, например 18:00-08:00
        return local_time >= start or local_time <= end

    def match(self, normalized_text: str) -> Trigger | None:
        for tr in self.triggers:
            if tr.match_mode != "substring":
                continue  # PoC: lemma/fuzzy позже
            if tr.phrase in normalized_text:
                return tr
        return None


def _parse_time(s: str | None) -> time_t | None:
    if not s:
        return None
    hh, mm = s.split(":")
    return time_t(int(hh), int(mm))


class EmergencyService:
    def __init__(self, topics: list[Topic], contacts: dict[str, Contact]):
        # сортируем темы по убыванию приоритета — побеждает старший приоритет
        self.topics: tuple[Topic, ...] = tuple(
            sorted(topics, key=lambda t: -t.priority)
        )
        self.contacts: dict[str, Contact] = contacts
        log.info(
            "emergency.loaded",
            topics=len(self.topics),
            contacts=len(self.contacts),
        )

    @classmethod
    def from_file(cls, path: str | Path) -> EmergencyService:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        contacts = {
            c["code"]: Contact(
                code=c["code"],
                name=c.get("name") or c["code"],
                phone=c.get("phone") or "",
                active=bool(c.get("active", True)),
            )
            for c in (raw.get("contacts") or [])
        }
        topics = []
        for t in raw.get("topics") or []:
            tw_raw = t.get("time_window")
            tw: tuple[time_t, time_t] | None
            if tw_raw is None:
                tw = None
            else:
                start = _parse_time(tw_raw[0])
                end = _parse_time(tw_raw[1])
                tw = (start, end) if start and end else None
            triggers = [
                Trigger(phrase=tr["phrase"].lower(), match_mode=tr.get("match_mode", "substring"))
                for tr in (t.get("triggers") or [])
            ]
            topics.append(Topic(
                name=t["name"],
                response_template=t["response_template"],
                priority=int(t.get("priority", 100)),
                cooldown_seconds=int(t.get("cooldown_seconds", 600)),
                time_window=tw,
                triggers=triggers,
            ))
        return cls(topics=topics, contacts=contacts)

    def render(self, template: str) -> str:
        def repl(m: re.Match[str]) -> str:
            ref = m.group(1)
            parts = ref.split(".", 1)
            code = parts[0]
            field_name = parts[1] if len(parts) > 1 else "phone"
            c = self.contacts.get(code)
            if c is None:
                return "[не задано]"
            v = c.render(field_name)
            return v if v else "[не задано]"
        return _PLACEHOLDER_RE.sub(repl, template).rstrip()

    def find_topic(self, text: str, local_time: time_t) -> tuple[Topic, Trigger] | None:
        """Первая по приоритету тема, у которой матчится триггер и есть рабочее окно."""
        norm = (text or "").lower()
        for topic in self.topics:
            if not topic.in_window(local_time):
                continue
            tr = topic.match(norm)
            if tr is not None:
                return topic, tr
        return None
