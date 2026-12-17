"""FastAPI route handlers for SaaS multi-tenancy, authentication, HH login, dashboard, and WebSockets."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.security import (
    authenticate_ws_user,
    COOKIE, digest, issue, revoke_all,
    get_current_admin,
    get_current_user,

    hash_password,
    verify_password,
)
from app.api.schemas import (
    AdminCreateUserRequest,
    AdminOverviewSummary,
    AdminResetPasswordRequest,
    AdminSettingsUpdateRequest,
    AdminUserItem,
    AdminUsersListResponse,
    ApplicationDetail,
    ApplicationListItem,
    ApplicationPagination,
    AuthConfigResponse,
    AuthTokenResponse,
    BotStatusResponse,
    CaptchaAttemptItem,
    CompanyStatPoint,
    DailyStatPoint,
    HHLoginResponse,
    HHLoginStartRequest,
    HHLoginVerifyRequest,
    LLMCallItem,
    LogsResponse,
    RegisterResponse,
    ResumeResponse,
    ResumeUpdateRequest,
    SettingsResponse,
    SettingsUpdateRequest,
    StandardResponse,
    StatsSummaryResponse,
    UserCredentialsUpdateRequest,
    UserLoginRequest,
    UserRegisterRequest,
    UserResponse,
    VacancySummary,
)
from app.api.state import user_state, forget_user
from app.db.models import LoginSession
from app.config import USERS_DIR, get_settings
from app.hh.roles import parse_roles
from app.hh.hybrid import load_policy, personal_resume, reset_screening
from app.api.schemas import SuggestRequest
from app.db.models import SearchDecision
from app.cover_letter.generator import CoverLetterGenerator
from app.db.database import get_session, get_session_dep
from app.db.models import Application, ApplicationStatus, DailyStats, User, Vacancy, VacancyStatus
from app.db.repositories import (
    count_applications,
    create_user,
    get_all_settings,
    get_application_detail,
    get_recent_daily_stats,
    get_setting,
    get_total_stats,
    get_user_by_email,
    get_user_by_id,
    list_all_users_with_stats,
    list_applications,
    list_vacancies,
    reset_application_for_retry,
    set_setting,
    update_user_bot_state,
    update_user_hh_status,
    upsert_vacancy,
)
from app.hh.web_login import cancel_hh_login, start_hh_login, verify_hh_code
from app.scheduler.service import scheduler_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["api"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _mask_secret(val: str | None, show_chars: int = 4) -> str:
    """Mask sensitive string leaving only trailing characters."""
    if not val:
        return ""
    if len(val) <= show_chars:
        return "***"
    return f"***{val[-show_chars:]}"


def _user_to_response(user: User) -> UserResponse:
    """Helper to convert ORM User to UserResponse."""
    return UserResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
        approval_status=getattr(user, "approval_status", "approved"),
        hh_phone=user.hh_phone,
        hh_is_connected=user.hh_is_connected,
        selected_resume_id=user.selected_resume_id,
        selected_resume_title=user.selected_resume_title,
        bot_enabled=user.bot_enabled,
        bot_status=user.bot_status,
        current_action=user.current_action,
        search_query=user.search_query,
        search_region=user.search_region,
        target_salary=user.target_salary,
        proxy_url=_mask_secret(user.proxy_url, 6) if user.proxy_url else None,
        gigachat_auth_key_masked=_mask_secret(user.gigachat_auth_key),
        last_run_at=user.last_run_at,
        created_at=user.created_at,
    )


def _admin_user_to_item(user: User, applications_count: int = 0) -> AdminUserItem:
    """Convert ORM User and app count into AdminUserItem."""
    return AdminUserItem(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
        approval_status=getattr(user, "approval_status", "approved"),
        registration_note=getattr(user, "registration_note", None),
        hh_phone=user.hh_phone,
        hh_is_connected=user.hh_is_connected,
        bot_enabled=user.bot_enabled,
        bot_status=user.bot_status,
        current_action=user.current_action,
        search_query=user.search_query,
        has_gigachat_key=bool(user.gigachat_auth_key and user.gigachat_auth_key.strip()),
        has_proxy=bool(user.proxy_url and user.proxy_url.strip()),
        applications_count=applications_count,
        last_run_at=user.last_run_at,
        created_at=user.created_at,
        approved_at=getattr(user, "approved_at", None),
    )


async def _are_registration_requests_allowed(session: AsyncSession) -> bool:
    """Return True if public registration access requests are enabled by admin."""
    val = await get_setting(session, "allow_registration_requests", default="true")
    return str(val).lower() != "false"


async def _get_target_user_or_404(session: AsyncSession, user_id: int) -> User:
    """Fetch user by ID or raise 404."""
    target = await get_user_by_id(session, user_id)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Пользователь #{user_id} не найден",
        )
    return target


# ═══════════════════════════════════════════════════════════════════════════
# 1. SaaS Authentication (Register / Login / Me)
# ═══════════════════════════════════════════════════════════════════════════


@router.get(
    "/auth/config",
    response_model=AuthConfigResponse,
    summary="Get public registration mode",
)
async def get_auth_config(
    session: AsyncSession = Depends(get_session_dep),
) -> AuthConfigResponse:
    """Return whether public registration creates the first admin, submits a pending request, or is closed."""
    user_count = (await session.execute(select(func.count(User.id)))).scalar_one() or 0
    if user_count == 0:
        return AuthConfigResponse(registration_mode="first_admin")
    allowed = await _are_registration_requests_allowed(session)
    return AuthConfigResponse(registration_mode="request" if allowed else "closed")


@router.post(
    "/auth/register",
    response_model=RegisterResponse,
    summary="Submit registration request (or bootstrap first admin)",
)
async def register(
    payload: UserRegisterRequest,
    response: Response,
    request: Request,
    session: AsyncSession = Depends(get_session_dep),
) -> RegisterResponse:
    """Create initial admin if DB is empty, or queue a pending registration request for admin review."""
    clean_email = payload.email.strip().lower()
    if not _EMAIL_RE.match(clean_email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите корректный email адрес",
        )

    user_count = (await session.execute(select(func.count(User.id)))).scalar_one() or 0
    is_first_user = user_count == 0
    if is_first_user:
        import secrets
        from app.vault import bootstrap_code
        code = bootstrap_code()
        if not code or not secrets.compare_digest((payload.bootstrap or "").encode(), code.encode()):
            raise HTTPException(403, "Введите код первого запуска с сервера")

    if not is_first_user:
        allowed = await _are_registration_requests_allowed(session)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Регистрация закрыта. Создать аккаунт может только администратор.",
            )

        pending_count = (
            await session.execute(
                select(func.count(User.id)).where(User.approval_status == "pending")
            )
        ).scalar_one() or 0
        if pending_count >= 50:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Слишком много нерассмотренных заявок. Попробуйте позже.",
            )

    existing = await get_user_by_email(session, clean_email)
    if existing:
        if getattr(existing, "approval_status", "approved") == "pending":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Заявка с этим email уже отправлена и ожидает одобрения администратора",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Пользователь с таким email уже зарегистрирован",
        )

    hashed_pw = hash_password(payload.password)
    now = datetime.now(timezone.utc)

    if is_first_user:
        user = await create_user(
            session,
            email=clean_email,
            hashed_password=hashed_pw,
            full_name=payload.full_name,
            is_admin=True,
            is_active=True,
            approval_status="approved",
            approved_at=now,
        )
        await session.commit()
        await session.refresh(user)

        await issue(session, user, response, request)
        logger.info("First admin user registered: #%d", user.id)
        return RegisterResponse(
            status="approved",
            message="Аккаунт администратора создан",
            user=_user_to_response(user),
        )

    user = await create_user(
        session,
        email=clean_email,
        hashed_password=hashed_pw,
        full_name=payload.full_name,
        is_admin=False,
        is_active=False,
        approval_status="pending",
        registration_note=payload.note,
    )
    await session.commit()
    logger.info("New registration request queued: #%d", user.id)
    return RegisterResponse(
        status="pending",
        message="Заявка отправлена администратору! Доступ откроется после одобрения.",
        user=None,
    )


@router.post(
    "/auth/login",
    response_model=AuthTokenResponse,
    summary="Log in with email and password",
)
async def login(
    payload: UserLoginRequest,
    response: Response,
    request: Request,
    session: AsyncSession = Depends(get_session_dep),
) -> AuthTokenResponse:
    """Verify credentials and issue a session."""
    user = await get_user_by_email(session, payload.email)
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный email или пароль",
        )

    approval = getattr(user, "approval_status", "approved")
    if approval == "pending":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ваша заявка ещё находится на рассмотрении у администратора",
        )
    if approval == "rejected":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ваша заявка на регистрацию была отклонена администратором",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Аккаунт заблокирован администратором",
        )

    await issue(session, user, response, request)

    logger.info("User logged in: #%d", user.id)
    return AuthTokenResponse(
        user=_user_to_response(user),
    )


@router.get(
    "/auth/me",
    response_model=UserResponse,
    summary="Get current logged in user profile",
)
async def get_me(user: User = Depends(get_current_user)) -> UserResponse:
    """Return profile of the current authenticated user."""
    return _user_to_response(user)


@router.post(
    "/auth/logout",
    response_model=StandardResponse,
    summary="Log out and clear session cookie",
)
async def logout(request: Request, response: Response, session: AsyncSession = Depends(get_session_dep)) -> StandardResponse:
    """Clear access_token cookie."""
    await session.execute(delete(LoginSession).where(
        LoginSession.digest == digest(request.cookies.get(COOKIE, ""))))
    await session.commit()
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
    response.delete_cookie("access_token")
    return StandardResponse(success=True, message="Вы успешно вышли")


# ═══════════════════════════════════════════════════════════════════════════
# 2. HH.ru Web Login Wizard (Phone -> SMS Code)
# ═══════════════════════════════════════════════════════════════════════════


@router.post(
    "/hh/login/start",
    response_model=HHLoginResponse,
    summary="Initiate HH.ru login: enter phone and request SMS code",
)
async def hh_login_start(
    payload: HHLoginStartRequest,
    user: User = Depends(get_current_user),
) -> HHLoginResponse:
    """Spawn browser session and send SMS verification code."""
    if user.bot_enabled or scheduler_service.worker.is_user_running(user.id):
        raise HTTPException(409, "Перед сменой сессии hh.ru остановите бота")
    res = await start_hh_login(
        user_id=user.id,
        phone=payload.phone,
        proxy_url=payload.proxy_url or user.proxy_url,
    )
    return HHLoginResponse(
        status=res.get("status", "code_sent"),
        message=res.get("message", "СМС отправлено"),
    )


@router.post(
    "/hh/login/verify",
    response_model=HHLoginResponse,
    summary="Verify SMS code and link HH.ru account",
)
async def hh_login_verify(
    payload: HHLoginVerifyRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> HHLoginResponse:
    """Verify SMS code, store session cookies, and extract user resumes."""
    if user.bot_enabled or scheduler_service.worker.is_user_running(user.id):
        raise HTTPException(409, "Перед сменой сессии hh.ru остановите бота")
    res = await verify_hh_code(user_id=user.id, code=payload.code)

    if res.get("status") == "success":
        resumes = res.get("resumes", [])
        sel_id = resumes[0]["id"] if resumes else None
        sel_title = resumes[0]["title"] if resumes else None

        await update_user_hh_status(
            session,
            user.id,
            hh_is_connected=True,
            selected_resume_id=sel_id,
            selected_resume_title=sel_title,
        )
        await session.commit()

    return HHLoginResponse(
        status=res.get("status", "error"),
        message=res.get("message", ""),
        resumes=res.get("resumes", []),
    )


@router.post(
    "/hh/login/cancel",
    response_model=StandardResponse,
    summary="Cancel pending HH.ru login session",
)
async def hh_login_cancel(user: User = Depends(get_current_user)) -> StandardResponse:
    """Close and cancel pending login browser session."""
    await cancel_hh_login(user.id)
    return StandardResponse(success=True, message="Сессия авторизации отменена")


# ═══════════════════════════════════════════════════════════════════════════
# 3. User Settings & Bot Controls
# ═══════════════════════════════════════════════════════════════════════════


async def _build_settings_response(session: AsyncSession, user: User) -> SettingsResponse:
    """Build SettingsResponse combining user DB overrides with config defaults."""
    settings = get_settings()

    async def _int_override(key: str, default: int) -> int:
        val = await get_setting(session, user.id, key)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                pass
        return default

    max_hour = await _int_override("max_applications_per_hour", settings.max_applications_per_hour)
    max_day = await _int_override("max_applications_per_day", settings.max_applications_per_day)
    min_delay = await _int_override("min_delay_between_applies_sec", settings.min_delay_between_applies_sec)
    max_delay = await _int_override("max_delay_between_applies_sec", settings.max_delay_between_applies_sec)
    interval_mins = await _int_override("search_interval_minutes", settings.search_interval_minutes)

    policy = await load_policy(session, user.id)
    return SettingsResponse(
        max_applications_per_hour=max_hour,
        max_applications_per_day=max_day,
        min_delay_between_applies_sec=min_delay,
        max_delay_between_applies_sec=max_delay,
        search_interval_minutes=interval_mins,
        hybrid=policy,
        search_query=user.search_query,
        search_region=user.search_region or settings.search_region,
        salary_from=settings.salary_from,
        experience=settings.experience,
        work_format=",".join(policy.formats),
        target_salary=user.target_salary or "180000",
        llm_provider=settings.llm_provider,
        gigachat_auth_key_masked=_mask_secret(user.gigachat_auth_key),
        gigachat_scope=user.gigachat_scope or settings.gigachat_scope,
        gigachat_model=settings.gigachat_model,
        deepseek_api_key_masked=_mask_secret(settings.deepseek_api_key.get_secret_value()),
        deepseek_model=settings.deepseek_model,
        llm_temperature=settings.llm_temperature,
        llm_max_tokens=settings.llm_max_tokens,
        ocr_endpoint=settings.ocr_endpoint,
        ocr_model=settings.ocr_model,
        ocr_max_retries=settings.ocr_max_retries,
    )


@router.get(
    "/user/settings",
    response_model=UserResponse,
    summary="Get user-specific settings and credentials",
)
async def get_user_settings(user: User = Depends(get_current_user)) -> UserResponse:
    """Return user configuration."""
    return _user_to_response(user)


@router.get(
    "/settings",
    response_model=SettingsResponse,
    summary="Get rate limits, timings, and system settings",
)
async def get_system_settings(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> SettingsResponse:
    """Return rate limits, timings, and general settings for the current user."""
    return await _build_settings_response(session, user)


async def _update_search(
    session: AsyncSession, user: User, query: str | None, region: int | None
) -> None:
    if query is not None:
        query = ", ".join(parse_roles(query))
        if len(query) > 256 or (not query and user.bot_enabled):
            raise HTTPException(422, "Укажите должности через запятую, до 256 символов")
    if region is not None and region < 1:
        raise HTTPException(422, "Укажите корректный ID региона")
    if (query is not None and query != user.search_query) or (
        region is not None and region != user.search_region
    ):
        if query is not None:
            user.search_query = query
        if region is not None:
            user.search_region = region
        await reset_screening(session, user.id)


@router.put(
    "/settings",
    response_model=SettingsResponse,
    summary="Update rate limits, timings, and system settings",
)
async def update_system_settings(
    payload: SettingsUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> SettingsResponse:
    """Persist rate limits and timings for the current user in the settings table."""
    await _update_search(session, user, payload.search_query, payload.search_region)
    if payload.max_applications_per_hour is not None:
        val = max(1, payload.max_applications_per_hour)
        await set_setting(session, user.id, "max_applications_per_hour", str(val))
    if payload.max_applications_per_day is not None:
        val = max(1, payload.max_applications_per_day)
        await set_setting(session, user.id, "max_applications_per_day", str(val))
    if payload.min_delay_between_applies_sec is not None:
        val = max(15, payload.min_delay_between_applies_sec)
        await set_setting(session, user.id, "min_delay_between_applies_sec", str(val))
    if payload.max_delay_between_applies_sec is not None:
        val = max(20, payload.max_delay_between_applies_sec)
        await set_setting(session, user.id, "max_delay_between_applies_sec", str(val))
    if payload.search_interval_minutes is not None:
        val = max(5, payload.search_interval_minutes)
        await set_setting(session, user.id, "search_interval_minutes", str(val))
        await set_setting(session, "search_interval_minutes", str(val))
        try:
            from app.scheduler.service import scheduler_service
            scheduler_service.reschedule(val)
        except Exception as exc:
            logger.debug("Could not reschedule job on settings update: %s", exc)

    await session.commit()
    logger.info("User #%d rate limits and timings updated", user.id)
    return await _build_settings_response(session, user)


@router.post(
    "/user/settings",
    response_model=UserResponse,
    summary="Update personal GigaChat key, proxy, search filters, and resume",
)
async def update_user_settings(
    payload: UserCredentialsUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> UserResponse:
    """Save user-specific configurations."""
    values: dict[str, Any] = {}

    if payload.gigachat_auth_key is not None and payload.gigachat_auth_key.strip():
        user.gigachat_auth_key = payload.gigachat_auth_key.strip()
    if payload.gigachat_scope is not None:
        values["gigachat_scope"] = payload.gigachat_scope.strip()
    if payload.proxy_url is not None:
        user.proxy_url = payload.proxy_url.strip() or None
    await _update_search(session, user, payload.search_query, payload.search_region)
    if payload.hybrid is not None:
        old = await load_policy(session, user.id)
        if payload.hybrid != old:
            await set_setting(session, user.id, "hybrid_search", payload.hybrid.model_dump_json())
            if old.model_copy(update={"show_reasons": payload.hybrid.show_reasons}) != payload.hybrid:
                await reset_screening(session, user.id)
    if payload.target_salary is not None:
        values["target_salary"] = payload.target_salary.strip()
    if payload.selected_resume_id is not None:
        values["selected_resume_id"] = payload.selected_resume_id.strip()
    if payload.selected_resume_title is not None:
        values["selected_resume_title"] = payload.selected_resume_title.strip()

    if values:
        stmt = update(User).where(User.id == user.id).values(**values)
        await session.execute(stmt)
    await session.commit()
    await session.refresh(user)

    logger.info("User #%d settings updated", user.id)
    return _user_to_response(user)


@router.post(
    "/user/bot/toggle",
    response_model=StandardResponse,
    summary="Toggle bot running status (on/off) for current user",
)
async def toggle_user_bot(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Toggle user bot execution."""
    if not user.bot_enabled and not parse_roles(user.search_query):
        raise HTTPException(400, "Укажите должность в настройках поиска")
    if not user.hh_is_connected and not user.bot_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Сначала подключите аккаунт hh.ru через веб-форму",
        )

    settings = get_settings()
    has_key = bool(
        (user.gigachat_auth_key and user.gigachat_auth_key.strip())
        or (settings.gigachat_auth_key and settings.gigachat_auth_key.get_secret_value())
    )
    if not has_key and not user.bot_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите ваш личный GigaChat Authorization Key в разделе 'Настройки' перед запуском бота",
        )

    if not user.bot_enabled and (await load_policy(session, user.id)).use_ai:
        if not await personal_resume(session, user.id):
            raise HTTPException(400, "Для оценки ИИ заполните резюме")
    new_state = not user.bot_enabled
    new_status = "idle" if new_state else "stopped"
    action = "Ожидание запуска" if new_state else "Остановлен"

    await update_user_bot_state(
        session,
        user.id,
        bot_enabled=new_state,
        bot_status=new_status,
        current_action=action,
    )
    await session.commit()

    if new_state:
        # Trigger immediate cycle for this user so they don't wait for the next periodic tick
        scheduler_service.trigger_user_now(user.id)
    else:
        # Stop currently running cycle for this user immediately
        scheduler_service.stop_user(user.id)

    logger.info("User #%d bot toggled: enabled=%s", user.id, new_state)
    return StandardResponse(
        success=True,
        message="Бот запущен" if new_state else "Бот остановлен",
    )


# ═══════════════════════════════════════════════════════════════════════════
# 4. User Dashboard Stats & Applications
# ═══════════════════════════════════════════════════════════════════════════


@router.get(
    "/user/stats",
    response_model=StatsSummaryResponse,
    summary="Get personal stats for the authenticated user",
)
@router.get(
    "/stats",
    response_model=StatsSummaryResponse,
    summary="Get personal stats (alias)",
)
async def get_user_stats(
    period: Annotated[Literal["7d", "30d", "all"], Query()] = "7d",
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> StatsSummaryResponse:
    """Return period summary and timeline for current user."""
    days = 30 if period == "30d" else (90 if period == "all" else 7)

    daily_rows = await get_recent_daily_stats(session, user_id=user.id, days=days)
    timeline = [
        DailyStatPoint(
            date=row.date.strftime("%Y-%m-%d"),
            applications=row.applications_count,
            responses=row.responses_count,
            interviews=row.interviews_count,
        )
        for row in daily_rows
    ]

    total_stats = await get_total_stats(session, user_id=user.id)
    total_apps = total_stats["sent"]
    total_resp = total_stats["responses"]
    total_intv = total_stats["interviews"]

    resp_rate = round((total_resp / total_apps * 100), 1) if total_apps > 0 else 0.0
    intv_rate = round((total_intv / total_apps * 100), 1) if total_apps > 0 else 0.0

    today_date = datetime.now(timezone.utc).date()
    today_stats = next((r for r in daily_rows if r.date == today_date), None)
    today_apps = today_stats.applications_count if today_stats else 0

    return StatsSummaryResponse(
        period=period,
        total_applications=total_apps,
        today_applications=today_apps,
        total_responses=total_resp,
        total_interviews=total_intv,
        response_rate_pct=resp_rate,
        interview_rate_pct=intv_rate,
        timeline=timeline,
        status_distribution={
            "sent": total_apps,
            "response": total_resp,
            "interview": total_intv,
            "pending": total_stats["pending"],
            "manual": total_stats["manual"],
        },
        top_companies=[],
    )


@router.get(
    "/user/applications",
    response_model=ApplicationPagination,
    summary="Get user's job applications list",
)
@router.get(
    "/applications",
    response_model=ApplicationPagination,
    summary="Get user's job applications list (alias)",
)
async def get_user_applications(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    status: ApplicationStatus | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> ApplicationPagination:
    """Return paginated list of user applications."""
    offset = (page - 1) * limit
    apps = await list_applications(session, user_id=user.id, status=status, limit=limit, offset=offset)
    total = await count_applications(session, user_id=user.id, status=status)

    items = [
        ApplicationListItem(
            id=a.id,
            vacancy_id=a.vacancy_id,
            vacancy=VacancySummary(
                id=a.vacancy.id,
                hh_id=a.vacancy.hh_id,
                title=a.vacancy.title,
                company=a.vacancy.company,
                salary=a.vacancy.salary,
                url=a.vacancy.url,
                status=a.vacancy.status.value,
                description=a.vacancy.description[:200] if a.vacancy.description else None,
            )
            if a.vacancy
            else None,
            status=a.status.value,
            cover_letter_preview=a.cover_letter[:150] if a.cover_letter else None,
            sent_at=a.sent_at,
            response_at=a.response_at,
            response_type=a.response_type,
            created_at=a.created_at,
        )
        for a in apps
    ]

    pages = (total + limit - 1) // limit if total > 0 else 1
    return ApplicationPagination(items=items, total=total, page=page, limit=limit, pages=pages)


@router.get(
    "/applications/{application_id}",
    response_model=ApplicationDetail,
    summary="Get full application details including cover letter and logs",
)
@router.get(
    "/user/applications/{application_id}",
    response_model=ApplicationDetail,
    summary="Get full application details (alias)",
)
async def get_application(
    application_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> ApplicationDetail:
    """Fetch details of a single application by ID."""
    app = await get_application_detail(session, application_id, user_id=user.id)
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application {application_id} not found",
        )

    vac_summary = VacancySummary(
        id=app.vacancy.id,
        hh_id=app.vacancy.hh_id,
        title=app.vacancy.title,
        company=app.vacancy.company,
        salary=app.vacancy.salary,
        url=app.vacancy.url,
        status=app.vacancy.status.value,
        description=app.vacancy.description,
    )

    captcha_items = [
        CaptchaAttemptItem(
            id=c.id,
            image_path=c.image_path,
            model_answer=c.model_answer,
            correct=c.correct,
            created_at=c.created_at,
        )
        for c in (app.captcha_attempts or [])
    ]

    llm_items = [
        LLMCallItem(
            id=l.id,
            provider=l.provider,
            model=l.model,
            prompt_tokens=l.prompt_tokens,
            completion_tokens=l.completion_tokens,
            latency_ms=l.latency_ms,
            created_at=l.created_at,
        )
        for l in (app.llm_calls or [])
    ]

    return ApplicationDetail(
        id=app.id,
        vacancy=vac_summary,
        cover_letter=app.cover_letter,
        status=app.status.value,
        sent_at=app.sent_at,
        response_at=app.response_at,
        response_type=app.response_type,
        created_at=app.created_at,
        captcha_attempts=captcha_items,
        llm_calls=llm_items,
    )


@router.post(
    "/applications/{application_id}/retry",
    response_model=StandardResponse,
    summary="Retry a failed or manual application",
)
async def retry_application(
    application_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Reset application and its vacancy status back to pending/new."""
    app = await reset_application_for_retry(session, application_id, user_id=user.id)
    if not app:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application {application_id} not found",
        )
    await session.commit()
    logger.info("Application #%d reset for retry by user #%d", application_id, user.id)
    return StandardResponse(message=f"Отклик #{application_id} сброшен для повторной отправки")


@router.post(
    "/user/vacancies/reset",
    response_model=StandardResponse,
    summary="Reset manual vacancies back to 'new' for retry",
)
@router.post(
    "/vacancies/reset",
    response_model=StandardResponse,
    summary="Reset manual vacancies (alias)",
)
@router.post(
    "/vacancies/reset-manual",
    response_model=StandardResponse,
    summary="Reset manual vacancies (alias)",
)
async def reset_user_vacancies(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Reset manual vacancies and delete failed applications for current user."""
    stmt_vac = (
        update(Vacancy)
        .where(Vacancy.user_id == user.id, Vacancy.status == VacancyStatus.manual)
        .values(status=VacancyStatus.new)
    )
    res_vac = await session.execute(stmt_vac)

    stmt_app = delete(Application).where(
        Application.user_id == user.id, Application.status == ApplicationStatus.manual
    )
    res_app = await session.execute(stmt_app)

    await set_setting(session, user.id, "search_current_page", "0")
    await session.commit()

    return StandardResponse(
        success=True,
        message=f"Сброшено {res_vac.rowcount} вакансий со статусом 'manual' обратно в 'new'.",
    )


# ═══════════════════════════════════════════════════════════════════════════
# 4. Resume Management
# ═══════════════════════════════════════════════════════════════════════════


@router.get("/resume", response_model=ResumeResponse, summary="Get candidate resume text")
async def get_resume(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> ResumeResponse:
    """Retrieve candidate resume stored in database settings for current user."""
    text = await personal_resume(session, user.id)
    updated = await get_setting(session, user.id, "resume_updated_at")
    return ResumeResponse(text=text or "", updated_at=updated)


@router.put("/resume", response_model=StandardResponse, summary="Update candidate resume text")
async def update_resume(
    payload: ResumeUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Save candidate resume text for current user."""
    await set_setting(session, user.id, "resume_text", payload.text)
    await reset_screening(session, user.id)
    await set_setting(
        session, user.id, "resume_updated_at", datetime.now(timezone.utc).isoformat()
    )
    await session.commit()
    logger.info("Resume text updated for user #%d (%d characters)", user.id, len(payload.text))
    return StandardResponse(message="Резюме успешно сохранено")


# ═══════════════════════════════════════════════════════════════════════════
# 5. Admin Panel — User Management & Approval Queue
# ═══════════════════════════════════════════════════════════════════════════


@router.get(
    "/admin/users",
    response_model=AdminUsersListResponse,
    summary="List all platform users, pending requests, and overview stats (Admin only)",
)
async def admin_list_users(
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> AdminUsersListResponse:
    """Return all user accounts with stats and registration mode flag."""
    rows = await list_all_users_with_stats(session)
    items = [_admin_user_to_item(u, cnt) for u, cnt in rows]

    summary = AdminOverviewSummary(
        total_users=len(items),
        pending_count=sum(1 for u in items if u.approval_status == "pending"),
        active_bots_count=sum(1 for u in items if u.bot_enabled and u.is_active),
        total_applications=sum(u.applications_count for u in items),
    )
    allow_requests = await _are_registration_requests_allowed(session)
    return AdminUsersListResponse(
        users=items,
        summary=summary,
        allow_registration_requests=allow_requests,
    )


@router.post(
    "/admin/users",
    response_model=AdminUserItem,
    summary="Manually create an already approved user (Admin only)",
)
async def admin_create_user(
    payload: AdminCreateUserRequest,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> AdminUserItem:
    """Create a user directly with approved status."""
    clean_email = payload.email.strip().lower()
    if not _EMAIL_RE.match(clean_email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Укажите корректный email адрес",
        )

    existing = await get_user_by_email(session, clean_email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Пользователь с таким email уже существует",
        )

    now = datetime.now(timezone.utc)
    user = await create_user(
        session,
        email=clean_email,
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name,
        is_admin=payload.is_admin,
        is_active=True,
        approval_status="approved",
        approved_at=now,
    )
    await session.commit()
    await session.refresh(user)
    logger.info("Admin #%d manually created user #%d", admin.id, user.id)
    return _admin_user_to_item(user, 0)


@router.post(
    "/admin/users/{user_id}/approve",
    response_model=StandardResponse,
    summary="Approve pending user registration request (Admin only)",
)
async def admin_approve_user(
    user_id: int,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Approve user registration and activate account."""
    target = await _get_target_user_or_404(session, user_id)
    target.is_active = True
    target.approval_status = "approved"
    target.approved_at = datetime.now(timezone.utc)
    await session.commit()
    logger.info("Admin #%d approved user #%d", admin.id, target.id)
    return StandardResponse(message=f"Пользователь {target.email} одобрен и активирован")


@router.post(
    "/admin/users/{user_id}/reject",
    response_model=StandardResponse,
    summary="Reject pending user registration request (Admin only)",
)
async def admin_reject_user(
    user_id: int,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Reject a user's registration request and keep account inactive."""
    target = await _get_target_user_or_404(session, user_id)
    if target.id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Нельзя отклонить самого себя",
        )
    await revoke_all(session, target.id)
    target.is_active = False
    target.approval_status = "rejected"
    target.bot_enabled = False
    target.bot_status = "stopped"
    scheduler_service.stop_user(target.id)
    await session.commit()
    logger.info("Admin #%d rejected user #%d", admin.id, target.id)
    return StandardResponse(message=f"Заявка {target.email} отклонена")


@router.post(
    "/admin/users/{user_id}/toggle-active",
    response_model=StandardResponse,
    summary="Block or unblock user access (Admin only)",
)
async def admin_toggle_user_active(
    user_id: int,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Toggle user active status; immediately stops bot if blocked."""
    target = await _get_target_user_or_404(session, user_id)
    if target.id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Нельзя заблокировать самого себя",
        )

    new_active = not target.is_active
    await revoke_all(session, target.id)
    target.is_active = new_active
    if new_active:
        if getattr(target, "approval_status", "approved") != "approved":
            target.approval_status = "approved"
            target.approved_at = datetime.now(timezone.utc)
    else:
        target.bot_enabled = False
        target.bot_status = "stopped"
        target.current_action = "Заблокирован администратором"
        scheduler_service.stop_user(target.id)

    await session.commit()
    logger.info("Admin #%d toggled active=%s for user #%d", admin.id, new_active, target.id)
    return StandardResponse(
        message=f"Пользователь {target.email} {'разблокирован' if new_active else 'заблокирован'}"
    )


@router.post(
    "/admin/users/{user_id}/stop-bot",
    response_model=StandardResponse,
    summary="Force stop a user's bot (Admin only)",
)
async def admin_stop_user_bot(
    user_id: int,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Stop bot execution for the target user."""
    target = await _get_target_user_or_404(session, user_id)
    target.bot_enabled = False
    target.bot_status = "stopped"
    target.current_action = "Остановлен администратором"
    scheduler_service.stop_user(target.id)
    await session.commit()
    logger.info("Admin #%d stopped bot for user #%d", admin.id, target.id)
    return StandardResponse(message=f"Бот пользователя {target.email} остановлен")


@router.post(
    "/admin/users/{user_id}/reset-password",
    response_model=StandardResponse,
    summary="Reset password for a user (Admin only)",
)
async def admin_reset_user_password(
    user_id: int,
    payload: AdminResetPasswordRequest,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Set a new password for the target user."""
    target = await _get_target_user_or_404(session, user_id)
    await revoke_all(session, target.id)
    target.hashed_password = hash_password(payload.password)
    await session.commit()
    logger.info("Admin #%d reset password for user #%d", admin.id, target.id)
    return StandardResponse(message=f"Пароль для {target.email} обновлён")


@router.delete(
    "/admin/users/{user_id}",
    response_model=StandardResponse,
    summary="Delete a user account and all its data (Admin only)",
)
async def admin_delete_user(
    user_id: int,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Delete user record, stop bot, and clean up browser session directory."""
    target = await _get_target_user_or_404(session, user_id)
    if target.id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Нельзя удалить собственный аккаунт администратора",
        )

    scheduler_service.stop_user(target.id)
    await cancel_hh_login(target.id)
    if scheduler_service.worker.is_user_running(target.id):
        raise HTTPException(409, "Дождитесь остановки бота перед удалением")
    target_email = target.email
    forget_user(target.id)
    await revoke_all(session, target.id)
    await session.delete(target)
    await session.commit()

    user_dir = USERS_DIR / str(user_id)
    if user_dir.exists():
        shutil.rmtree(user_dir, ignore_errors=True)

    logger.info("Admin #%d deleted user #%d", admin.id, user_id)
    return StandardResponse(message=f"Пользователь {target_email} удалён")


@router.put(
    "/admin/settings",
    response_model=StandardResponse,
    summary="Update platform access policy (Admin only)",
)
async def admin_update_settings(
    payload: AdminSettingsUpdateRequest,
    admin: User = Depends(get_current_admin),
    session: AsyncSession = Depends(get_session_dep),
) -> StandardResponse:
    """Toggle whether public registration requests are accepted."""
    await set_setting(
        session,
        "allow_registration_requests",
        "true" if payload.allow_registration_requests else "false",
    )
    await session.commit()
    logger.info(
        "Admin #%d set allow_registration_requests=%s",
        admin.id,
        payload.allow_registration_requests,
    )
    return StandardResponse(
        message=(
            "Приём заявок на регистрацию включён"
            if payload.allow_registration_requests
            else "Регистрация закрыта: создавать аккаунты может только администратор"
        )
    )


# ═══════════════════════════════════════════════════════════════════════════
# 6. Backward Compatibility & System Endpoints
# ═══════════════════════════════════════════════════════════════════════════


@router.get("/bot/status", response_model=BotStatusResponse)
async def get_bot_status(
    user: User | None = Depends(get_current_user),
    session: AsyncSession = Depends(get_session_dep),
) -> BotStatusResponse:
    """Return bot status for authenticated user (sanitized status if unauthenticated)."""
    if user:
        return BotStatusResponse(
            status=user.bot_status if user.bot_enabled else "stopped",
            is_running=user.bot_enabled,
            current_action=user.current_action,
            current_vacancy=None,
            uptime_seconds=0,
            last_run=user.last_run_at,
            next_run=None,
            applications_today=0,
            applications_this_hour=0,
            limits={},
            error_message=user.last_error,
        )

    return BotStatusResponse(
        status="stopped",
        is_running=False,
        current_action="Требуется авторизация",
        current_vacancy=None,
        uptime_seconds=0,
        last_run=None,
        next_run=None,
        applications_today=0,
        applications_this_hour=0,
        limits={},
        error_message=None,
    )


@router.get("/logs", response_model=LogsResponse)
async def get_logs(
    limit: int = 100,
    user: User = Depends(get_current_user),
) -> LogsResponse:
    """Fetch only the authenticated user’s recent events."""
    all_logs = user_state(user.id).get_logs(limit)
    return LogsResponse(logs=all_logs, total=len(all_logs))


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    from app.auth.guard import allowed_origin
    if websocket.query_params or not allowed_origin(websocket, required=True):
        await websocket.close(code=1008)
        return
    token = websocket.cookies.get(COOKIE)
    previous = None
    connected = False
    try:
        while True:
            async with get_session() as session:
                user = await authenticate_ws_user(token, session)
                if not user:
                    await websocket.close(code=1008)
                    return
                state = user_state(user.id)
                status_data = await get_bot_status(user, session)
                if user.bot_enabled and state.is_running:
                    status_data.current_action = state.current_action
                    status_data.current_vacancy = state.current_vacancy
                logs = state.get_logs(200)
                signature = (status_data.model_dump_json(), logs[-1].timestamp if logs else None)
            if not connected:
                await websocket.accept()
                connected = True
            if previous != signature:
                await websocket.send_json({"type":"bot_status", "data":status_data.model_dump(mode="json")})
                await websocket.send_json({"type":"logs_snapshot", "data":[x.model_dump() for x in logs]})
                previous = signature
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=2)
                await asyncio.sleep(0.5)
            except asyncio.TimeoutError:
                pass
    except WebSocketDisconnect:
        return


@router.post("/search/suggest")
async def suggest_roles(payload: SuggestRequest, user: User = Depends(get_current_user),
                        session: AsyncSession = Depends(get_session_dep)):
    primary = parse_roles(payload.query)
    if not primary:
        raise HTTPException(422, "Сначала укажите основную должность")
    if not (user.gigachat_auth_key or get_settings().gigachat_auth_key.get_secret_value()):
        raise HTTPException(400, "Сначала сохраните ключ GigaChat")
    resume = await personal_resume(session, user.id)
    generator = CoverLetterGenerator(user.gigachat_auth_key, user.gigachat_scope)
    try:
        roles = await generator.suggest(session, ", ".join(primary), resume)
        await session.commit()
    except Exception:
        raise HTTPException(502, "Не удалось получить предложения GigaChat. Проверьте ключ или добавьте должности вручную.")
    return {"roles": [r for r in roles if r.casefold() not in {p.casefold() for p in primary}]}


@router.get("/search/stats")
async def search_stats(period: Literal["7d", "30d", "all"] = "7d",
                       user: User = Depends(get_current_user),
                       session: AsyncSession = Depends(get_session_dep)):
    d = SearchDecision
    filters = [d.user_id == user.id]
    if period != "all":
        filters.append(d.checked_at >= datetime.now(timezone.utc) - timedelta(days=int(period[:-1])))
    counts = dict((await session.execute(
        select(d.category, func.count()).where(*filters).group_by(d.category)
    )).all())
    rows = (await session.scalars(
        select(d).where(*filters).order_by(d.checked_at.desc()).limit(30)
    )).all()
    show = (await load_policy(session, user.id)).show_reasons
    return {"counts": counts, "total": sum(counts.values()), "recent": [
        {"id": row.hh_id, "title": row.title, "category": row.category,
         "score": row.score, "threshold": row.threshold,
         "reason": row.reason if show else "", "checked_at": row.checked_at}
        for row in rows
    ]}
