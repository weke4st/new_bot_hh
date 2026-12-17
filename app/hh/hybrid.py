"""Per-user search policy and screening history."""
import re
from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SearchDecision, User, Vacancy, VacancyStatus
from app.db.repositories import get_setting, set_setting
from app.hh.roles import _normalize, is_vacancy_relevant

Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=90,
                                       pattern=r'^[^,"\n\r]+$')]


class HybridSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["strict", "balanced", "extended"] = "balanced"
    threshold: int = Field(default=75, ge=0, le=100)
    formats: list[Literal["remote", "hybrid"]] = Field(
        default_factory=lambda: ["remote", "hybrid"], min_length=1, max_length=2
    )
    related: list[Term] = Field(default_factory=list, max_length=20)
    required: list[Term] = Field(default_factory=list, max_length=30)
    excluded: list[Term] = Field(default_factory=list, max_length=30)
    use_ai: bool = True
    show_reasons: bool = True

    @model_validator(mode="after")
    def check_options(self):
        if any(not re.search(r"\w", term) or term.upper() in {"AND","NOT","OR"}
               for term in [*self.related, *self.required, *self.excluded]):
            raise ValueError("Укажите слова или фразы")
        if self.mode == "extended" and not self.use_ai:
            raise ValueError("Для расширенного поиска нужна оценка ИИ")
        return self

    def query(self, primary: str) -> str:
        return primary if self.mode == "strict" else ", ".join([primary, *self.related])

    def check(self, primary: str, title: str, description: str | None = None):
        matched, reason = is_vacancy_relevant(
            title, self.query(primary), require_keyword_match=self.mode != "extended"
        )
        if not matched:
            return "title", reason
        text = _normalize(title + " " + (description or ""))
        for term in self.excluded:
            if contains(text, term):
                return "excluded", f"Стоп-слово «{term}»"
        if description is not None:
            missing = [term for term in self.required if not contains(text, term)]
            if missing:
                return "skills", "Не найдены навыки: " + ", ".join(missing)
        return None


def contains(text: str, term: str) -> bool:
    # Skills and exclusions are literal phrases, without job-title aliases.
    return bool(re.search(r"(?<![\w+#.])" + re.escape(_normalize(term)) + r"(?![\w+#]|\.\w)", text))


async def load_policy(session: AsyncSession, uid: int) -> HybridSettings:
    raw = await get_setting(session, uid, "hybrid_search")
    return HybridSettings.model_validate_json(raw) if raw else HybridSettings()


async def reset_screening(session: AsyncSession, uid: int):
    await set_setting(session, uid, "search_current_page", "0")
    # Reconsider old cards only if the new HH search actually returns them.
    await set_setting(session, uid, "search_reset_at", datetime.now(timezone.utc).isoformat())
    await session.execute(update(Vacancy).where(
        Vacancy.user_id == uid, Vacancy.status == VacancyStatus.new
    ).values(status=VacancyStatus.skipped))


async def personal_resume(session: AsyncSession, uid: int) -> str:
    text = await get_setting(session, uid, "resume_text")
    if text is None and await session.scalar(select(User.is_admin).where(User.id == uid)):
        text = await get_setting(session, "resume_text")
    return (text or "").strip()


async def record(session: AsyncSession, uid: int, hh_id: str, title: str,
                 category: str, reason: str, score=None, threshold=None):
    decision = await session.get(SearchDecision, (uid, hh_id))
    if decision is None:
        decision = SearchDecision(user_id=uid, hh_id=hh_id)
        session.add(decision)
    decision.title = title
    decision.category = category
    decision.reason = reason
    decision.score = score
    decision.threshold = threshold
    decision.checked_at = datetime.now(timezone.utc)
    await session.flush()


def format_rejection(label: str, formats: list[str]):
    """Read only HH's structured work-format field, never free text."""
    text = _normalize(label)
    found = set()
    if contains(text, "удаленно") or contains(text, "remote"):
        found.add("remote")
    if contains(text, "гибрид") or contains(text, "hybrid"):
        found.add("hybrid")
    if found.intersection(formats):
        return None
    if not text:
        return "format_unknown", "Формат работы не подтверждён"
    return "format", label.strip()[:160]
