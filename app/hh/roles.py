"""One set of explicit job titles for HH search and local screening."""

import re
from functools import lru_cache

# Equivalents only. Adjacent roles must be requested separately.
_GROUPS = (
    ("DevOps", "девопс", "Dev Ops"),
    ("DevOps engineer", "DevOps инженер", "инженер DevOps", "девопс инженер"),
    ("Python разработчик", "разработчик Python", "Python developer"),
    ("SRE", "site reliability engineer"),
    ("QA", "тестировщик", "инженер по тестированию", "QA engineer"),
    ("системный администратор", "сисадмин", "sysadmin", "system administrator"),
    ("менеджер по продажам", "sales manager"),
    ("бухгалтер", "accountant"),
    ("графический дизайнер", "graphic designer"),
    ("бизнес-аналитик", "business analyst"),
    ("аналитик данных", "data analyst"),
    ("учитель английского языка", "преподаватель английского языка"),
    ("рекрутер", "recruiter"),
)


def _normalize(text: str) -> str:
    text = text.casefold().replace("ё", "е")
    return " ".join(re.sub(r"[-‐‑–—]+", " ", text).split())


_ALIASES = {_normalize(name): group for group in _GROUPS for name in group}


def parse_roles(query: str) -> tuple[str, ...]:
    roles = []
    for part in re.split(r",|\s+OR\s+", query or ""):
        name = " ".join(part.replace('"', "").split())
        if re.search(r"\w", name) and name.upper() not in {"AND", "NOT", "OR"}:
            roles.append(name)
    return tuple(dict.fromkeys(roles))


@lru_cache(maxsize=256)
def _variants(query: str) -> tuple[str, ...]:
    names = (
        alias
        for role in parse_roles(query)
        for alias in _ALIASES.get(_normalize(role), (role,))
    )
    return tuple(dict.fromkeys(names))


def expand_query_for_hh(query: str) -> str:
    variants = _variants(query)
    if not variants:
        raise ValueError("Укажите хотя бы одну должность")
    return " OR ".join(f'"{name}"' if " " in name else name for name in variants)


@lru_cache(maxsize=256)
def _pattern(query: str) -> re.Pattern[str]:
    phrases = "|".join(re.escape(_normalize(name)) for name in _variants(query))
    return re.compile(r"(?<![\w+#.])(?:" + phrases + r")(?![\w+#]|\.\w)")


def is_vacancy_relevant(
    title: str,
    query: str,
    stop_words: list[str] | None = None,
    require_keyword_match: bool = True,
) -> tuple[bool, str]:
    normalized = _normalize(title)
    if not normalized or not _variants(query):
        return False, "Не указана должность"
    for word in stop_words or ():
        if word.strip() and _normalize(word) in normalized:
            return False, f"Заголовок содержит стоп-слово '{word}'"
    if require_keyword_match and not _pattern(query).search(normalized):
        return False, "В заголовке нет указанной должности или её синонима"
    return True, "OK"
