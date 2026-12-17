"""Opaque revocable sessions. Only a digest is stored in the database."""
import hashlib
import secrets
import time

import bcrypt
from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import get_session_dep
from app.db.models import LoginSession, User

COOKIE = "__Host-hh_session"
TTL = 12 * 3600


def hash_password(password: str) -> str:
    if len(password.encode()) > 72 or len(password) < 10:
        raise HTTPException(422, "Пароль должен содержать минимум 10 символов и до 72 байт")
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode()


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode(), hashed_password.encode())
    except ValueError:
        return False


def digest(value: str):
    return hashlib.sha256(value.encode()).hexdigest()


async def issue(session, user, response: Response, request: Request):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    old = request.cookies.get(COOKIE, "")
    await session.execute(delete(LoginSession).where(
        (LoginSession.expires <= now) | (LoginSession.digest == digest(old))))
    session.add(LoginSession(digest=digest(token), user_id=user.id, expires=now + TTL))
    await session.commit()
    response.delete_cookie("access_token")
    response.set_cookie(COOKIE, token, max_age=TTL, httponly=True, secure=True, samesite="strict")


async def revoke_all(session, uid):
    await session.execute(delete(LoginSession).where(LoginSession.user_id == uid))


async def authenticate_ws_user(token, session):
    if not token:
        return None
    return await session.scalar(select(User).join(LoginSession).where(
        LoginSession.digest == digest(token), LoginSession.expires > int(time.time()),
        User.is_active.is_(True), User.approval_status == "approved"
    ))


async def get_current_user(request: Request, session: AsyncSession = Depends(get_session_dep)) -> User:
    user = await authenticate_ws_user(request.cookies.get(COOKIE), session)
    if not user:
        raise HTTPException(401, "Требуется авторизация")
    return user


async def get_current_admin(user: User = Depends(get_current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "Доступ разрешён только администратору")
    return user
