"""Tests for SaaS admin panel, registration request approval workflow, and security hardening."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.database import get_session_dep
from app.db.models import Base
from app.main import create_app


@pytest.fixture
async def saas_client():
    """Create isolated in-memory DB and AsyncClient for SaaS auth & admin tests."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )

    app = create_app()

    async def override_get_session():
        async with session_factory() as sess:
            yield sess

    app.dependency_overrides[get_session_dep] = override_get_session

    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test", headers={"X-HH-Panel":"1"}) as client:
        yield client, session_factory

    await engine.dispose()


@pytest.mark.asyncio
async def test_registration_approval_and_admin_workflow(saas_client) -> None:
    """Test first admin bootstrap, pending approval queue, manual creation, blocking, and closed mode."""
    client, _ = saas_client

    # Anonymous access to logs must be rejected
    assert (await client.get("/api/logs")).status_code == 401

    # Initially DB is empty -> first_admin mode
    cfg1 = await client.get("/api/auth/config")
    assert cfg1.status_code == 200
    assert cfg1.json()["registration_mode"] == "first_admin"

    # First user becomes admin immediately
    r1 = await client.post(
        "/api/auth/register",
        json={"bootstrap":"test-code","email": "admin@example.com", "password": "password123", "full_name": "Owner"},
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "approved"
    assert r1.json()["user"]["is_admin"] is True
    admin_headers = {"cookie": "__Host-hh_session=" + client.cookies["__Host-hh_session"]}

    # Mode switches to request-approval
    cfg2 = await client.get("/api/auth/config")
    assert cfg2.json()["registration_mode"] == "request"

    # Second user submits request -> pending, no token issued
    r2 = await client.post(
        "/api/auth/register",
        json={
            "email": "guest@example.com",
            "password": "password123",
            "full_name": "Guest",
            "note": "@guest_tg",
        },
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "pending"
    assert "access_token" not in r2.json()

    # Pending user cannot log in yet
    assert (
        await client.post(
            "/api/auth/login", json={"bootstrap":"test-code","email": "guest@example.com", "password": "password123"}
        )
    ).status_code == 403

    # Admin sees pending request and approves it
    users_resp = await client.get("/api/admin/users", headers=admin_headers)
    assert users_resp.status_code == 200
    assert users_resp.json()["summary"]["pending_count"] == 1
    guest_id = next(u["id"] for u in users_resp.json()["users"] if u["email"] == "guest@example.com")

    assert (
        await client.post(f"/api/admin/users/{guest_id}/approve", headers=admin_headers)
    ).status_code == 200

    # Guest can now log in, but cannot access admin API
    client.cookies.clear()
    guest_login = await client.post(
        "/api/auth/login", json={"bootstrap":"test-code","email": "guest@example.com", "password": "password123"}
    )
    assert guest_login.status_code == 200
    guest_headers = {"cookie": "__Host-hh_session=" + client.cookies["__Host-hh_session"]}
    assert (await client.get("/api/admin/users", headers=guest_headers)).status_code == 403

    # Admin blocks guest -> active token rejected immediately
    assert (
        await client.post(f"/api/admin/users/{guest_id}/toggle-active", headers=admin_headers)
    ).status_code == 200
    assert (await client.get("/api/auth/me", headers=guest_headers)).status_code == 401

    # Admin creates a user directly
    manual_resp = await client.post(
        "/api/admin/users",
        headers=admin_headers,
        json={
            "email": "direct@example.com",
            "password": "password123",
            "full_name": "Direct",
            "is_admin": False,
        },
    )
    assert manual_resp.status_code == 200
    assert manual_resp.json()["approval_status"] == "approved"

    # Admin switches off public requests -> public signup forbidden
    assert (
        await client.put(
            "/api/admin/settings",
            headers=admin_headers,
            json={"allow_registration_requests": False},
        )
    ).status_code == 200
    assert (await client.get("/api/auth/config")).json()["registration_mode"] == "closed"
    assert (
        await client.post(
            "/api/auth/register",
            json={"bootstrap":"test-code","email": "blocked@example.com", "password": "password123", "full_name": "X"},
        )
    ).status_code == 403


async def test_personal_search_settings_drive_collection(saas_client, monkeypatch):
    from unittest.mock import AsyncMock
    from urllib.parse import parse_qs, urlsplit

    from app.db.repositories import get_setting, set_setting
    from app.hh.client import HHClient

    client, factory = saas_client
    registered = await client.post("/api/auth/register", json={"bootstrap":"test-code",
        "email": "search@example.com", "password": "password123", "full_name": "Owner",
    })
    uid = registered.json()["user"]["id"]
    async with factory() as session:
        await set_setting(session, uid, "search_current_page", "7")
        await set_setting(session, uid, "search_query", "DevOps")
        await session.commit()

    saved = await client.post("/api/user/settings", json={
        "search_query": " Бухгалтер, , Курьер ", "search_region": 2, "target_salary": "70000",
    })
    assert saved.json()["search_query"] == "Бухгалтер, Курьер"
    browser = AsyncMock()
    hh = HHClient(browser, user_id=uid)
    monkeypatch.setattr("app.hh.client.random_pause", AsyncMock())
    hh.parser.parse_search_page = AsyncMock(return_value=[
        {"title": "DevOps Engineer", "hh_id": "1", "url": "https://hh.ru/vacancy/1"},
        {"title": "Главный бухгалтер", "hh_id": "2", "url": "https://hh.ru/vacancy/2"},
    ])
    async with factory() as session:
        assert await get_setting(session, uid, "search_current_page") == "0"
        vacancies = await hh.search_and_collect(session)
        assert [v.hh_id for v in vacancies] == ["2"]
        page = browser.get_page.return_value
        params = parse_qs(urlsplit(page.goto.call_args.args[0]).query)
        assert params["area"] == ["2"]
        assert "Курьер" in params["text"][0]

    updated = await client.put("/api/settings", json={"search_query": "Юрист"})
    assert updated.json()["search_query"] == "Юрист"
    async with factory() as session:
        assert not await hh.apply_to_vacancy(session, vacancies[0])
        assert page.goto.await_count == 1

    await client.post("/api/user/settings", json={"search_query": " , "})
    response = await client.post("/api/user/bot/toggle")
    assert "должность" in response.json()["detail"]


async def test_hybrid_preferences_and_stats(saas_client, monkeypatch):
    from unittest.mock import AsyncMock

    from app.cover_letter.generator import CoverLetterGenerator
    from app.db.repositories import create_user
    from app.hh.hybrid import record

    client, factory = saas_client
    registered = await client.post("/api/auth/register", json={"bootstrap":"test-code",
        "email": "hybrid@example.com", "password": "password123", "full_name": "Owner",
    })
    uid = registered.json()["user"]["id"]
    defaults = (await client.get("/api/settings")).json()["hybrid"]
    assert defaults["threshold"] == 75
    assert defaults["formats"] == ["remote", "hybrid"]
    assert defaults["mode"] == "balanced"
    payload = {**defaults, "threshold": 88, "formats": ["remote"],
               "related": ["Специалист по сопровождению"], "show_reasons": False}
    response = await client.post("/api/user/settings", json={
        "search_query":"DevOps", "hybrid":payload, "gigachat_auth_key":"test-key",
    })
    assert response.status_code == 200
    invalid = await client.post("/api/user/settings", json={"hybrid":{"threshold":120}})
    assert invalid.status_code == 422
    fake = AsyncMock(return_value=('{"roles":["DevOps","Инженер эксплуатации"]}',5,5,20))
    monkeypatch.setattr(CoverLetterGenerator, "_generate_gigachat", fake)
    suggestions = await client.post("/api/search/suggest", json={"query":"DevOps"})
    assert suggestions.json() == {"roles":["Инженер эксплуатации"]}
    assert (await client.get("/api/settings")).json()["hybrid"] == payload

    async with factory() as session:
        other = await create_user(session, email="other@example.com", hashed_password="x")
        await record(session, other.id, "1", "Другое", "passed", "Скрыто")
        await record(session, uid, "1", "Инженер", "title", "Не подходит")
        await record(session, uid, "1", "Инженер", "low", "Мало опыта", 80, 88)
        await session.commit()
    data = (await client.get("/api/search/stats?period=7d")).json()
    assert data["counts"] == {"low":1} and data["total"] == 1
    assert data["recent"][0]["score"] == 80
    assert data["recent"][0]["reason"] == ""


async def test_cookie_and_user_isolation(saas_client):
    from app.api.state import user_state
    from app.auth.security import COOKIE
    from app.db.models import User, LoginSession
    from sqlalchemy import select
    client, factory = saas_client
    data = {"email":"owner@example.org","password":"long-test-password"}
    assert (await client.post("/api/auth/register",json=data)).status_code == 403
    response = await client.post("/api/auth/register",json={**data, "bootstrap":"test-code"})
    assert "access_token" not in response.json()
    cookie = response.headers["set-cookie"]
    assert all(x in cookie for x in ["HttpOnly","Secure","SameSite=strict",COOKIE])
    token = client.cookies[COOKIE]
    uid = response.json()["user"]["id"]
    user_state(uid).event("owner-only")
    user_state(uid+1).event("another user")
    logs = await client.get("/api/logs")
    assert "owner-only" in logs.text and "another user" not in logs.text
    result = await client.post("/api/user/settings",json={
        "gigachat_auth_key":"example-key-private", "proxy_url":"http://demo:password@example.org"
    })
    assert result.status_code == 200 and "example-key-private" not in result.text
    async with factory() as db:
        raw = (await db.execute(text("select gigachat_auth_key,proxy_url from users"))).one()
        assert all(x.startswith("hh:v1:") for x in raw)
        assert "password" not in raw[1] and "example-key-private" not in raw[0]
        assert (await db.get(User,uid)).gigachat_auth_key == "example-key-private"
        assert token != await db.scalar(select(LoginSession.digest))
    assert (await client.post("/api/auth/logout", headers={"Origin":"https://other.invalid"})).status_code == 403
    assert (await client.post("/api/auth/logout", headers={"X-HH-Panel":""})).status_code == 403
    assert (await client.post("/api/auth/logout")).status_code == 200
    assert (await client.get("/api/auth/me",headers={"cookie":COOKIE+"="+token})).status_code == 401


async def test_legacy_migration(saas_client):
    from app.migrate import convert
    from app.db.repositories import create_user
    from app.db.models import User
    _, factory = saas_client
    async with factory() as db:
        u = await create_user(db,email="test@example.org",hashed_password="dummy")
        u._gigachat_auth_key = "legacy-key"
        await db.commit()
        await convert(db,True)
        await db.commit()
        encrypted = u._gigachat_auth_key
        await convert(db,True)
        assert u._gigachat_auth_key == encrypted and u.gigachat_auth_key == "legacy-key"
        assert "legacy-key" not in encrypted
