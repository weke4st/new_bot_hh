import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Application, Base, SearchDecision, VacancyStatus
from app.db.repositories import create_user, set_setting, upsert_vacancy
from app.hh.client import HHClient
from app.hh.hybrid import HybridSettings, format_rejection, load_policy
from app.hh.parser import build_search_url


def test_filters():
    h = HybridSettings(related=["Специалист по сопровождению"], required=["Linux","C++"],
                       excluded=["продажи"])
    title = "Специалист по сопровождению"
    assert h.check("DevOps", title) is None
    assert h.check("DevOps", title, "Linux и C++") is None
    assert h.check("DevOps", title, "Linux и C#")[0] == "skills"
    assert h.check("DevOps", title, "Продажи")[0] == "excluded"
    h.mode = "strict"
    assert h.check("DevOps", title)[0] == "title"
    assert h.query("DevOps") == "DevOps"
    h.mode = "extended"
    assert h.check("DevOps", "Инженер") is None
    params = parse_qs(urlsplit(build_search_url(h.query("DevOps"), work_format=h.formats,
                                               search_field=None)).query)
    assert params["work_format"] == ["REMOTE","HYBRID"]
    assert title in params["text"][0]
    assert "search_field" not in params and "schedule" not in params


@pytest.mark.parametrize("values", [
    {"threshold": -1}, {"threshold": 101}, {"threshold": True}, {"formats": []},
    {"formats": ["office"]}, {"mode": "extended", "use_ai": False},
])
def test_invalid(values):
    with pytest.raises(ValidationError):
        HybridSettings(**values)


@pytest.mark.parametrize("label,selected,allowed", [
    ("Формат работы: на месте работодателя или гибрид", ["hybrid"], True),
    ("на месте работодателя или гибрид", ["remote"], False),
    ("Удалённо", ["remote"], True), ("удаленно", ["hybrid"], False),
    ("на месте работодателя", ["remote","hybrid"], False),
    ("разъездной", ["remote","hybrid"], False), ("", ["remote","hybrid"], False),
])
def test_formats(label,selected,allowed):
    assert (format_rejection(label,selected) is None) == allowed


@pytest.mark.parametrize("label,score,category", [
    ("на месте работодателя", 99, "format"), ("", 98, "format_unknown"),
    ("удалённо", 74, "low"), ("гибрид", 75, "passed"),
    ("удалённо", 101, "error"), ("гибрид", None, "error"),
])
async def test_live_card_screening(label, score, category, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        user = await create_user(session, email="a@test.com", hashed_password="x")
        other = await create_user(session, email="b@test.com", hashed_password="x")
        user.search_query = "DevOps"
        policy = HybridSettings(related=["Инженер сопровождения"])
        await set_setting(session, user.id, "hybrid_search", policy.model_dump_json())
        assert not (await load_policy(session, other.id)).related
        await set_setting(session, user.id, "resume_text", "Linux, Docker")
        v = await upsert_vacancy(session,user_id=user.id,hh_id="123",title="Инженер сопровождения",
                                 company="А",description="",url="https://hh.ru/vacancy/123")
        await session.commit()
        browser = AsyncMock()
        hh = HHClient(browser, user_id=user.id)
        monkeypatch.setattr("app.hh.client.random_pause", AsyncMock())
        monkeypatch.setattr("app.hh.client.imitate_reading", AsyncMock())
        fields = {"title":v.title,"description":"Docker, Linux, удалённо", "work_format":label}
        async def element(selector):
            for key, value in fields.items():
                if value and selector == hh.selectors["vacancy"][key]:
                    return AsyncMock(inner_text=AsyncMock(return_value=value))
            return None
        browser.get_page.return_value.query_selector.side_effect = element
        result = json.dumps({"score":score,"reason":"Проверка","letter":"Текст письма " * 15})
        mock = AsyncMock(return_value=(result,100,50,5))
        hh.letter_generator._generate_gigachat = mock
        # The mock deliberately has no submit button.
        await hh.apply_to_vacancy(session, v)
        d = await session.get(SearchDecision,(user.id,v.hh_id))
        assert d.category == category
        assert mock.await_count == (0 if category.startswith("format") else 1)
        app = await session.scalar(select(Application))
        assert bool(app) == (category=="passed")
        if category=="low":
            assert d.threshold == 75 and d.score == 74
            assert v.status == VacancyStatus.skipped
    await engine.dispose()
