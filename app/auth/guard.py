"""Same-origin panel access, with no cross-origin credential sharing."""
import time
from collections import defaultdict, deque

from fastapi import Request
from fastapi.responses import JSONResponse

from app.config import get_settings

_attempts = defaultdict(deque)


def allowed_origin(connection, required=False):
    origin = connection.headers.get("origin")
    host = connection.headers.get("host", "")
    configured = get_settings().public_origin.rstrip("/")
    if connection.url.scheme in {"http", "ws"} and connection.url.hostname not in {"localhost", "127.0.0.1", "::1"} and not configured:
        return False
    expected = configured or f"https://{host}"
    if not configured and connection.url.hostname in {"localhost", "127.0.0.1", "::1"}:
        if connection.url.scheme in {"http", "ws"}:
            expected = f"http://{host}"
    if not expected.startswith("https://") and connection.url.hostname not in {"localhost","127.0.0.1","::1"}:
        return False
    if configured and configured != f"https://{host}":
        return False
    return origin == expected if origin or required else True


async def protect(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        if not allowed_origin(request) or request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail":"Недопустимый источник запроса"}, 403)
        if request.method not in {"GET", "HEAD"} and request.headers.get("x-hh-panel") != "1":
            return JSONResponse({"detail":"Требуется заголовок панели"}, 403)
        if request.url.path.rstrip("/") in {"/api/auth/login", "/api/auth/register"}:
            now = time.monotonic()
            key = request.client.host if request.client else "local"
            for addr in list(_attempts):
                if _attempts[addr][-1] <= now - 60:
                    del _attempts[addr]
            history = _attempts[key]
            while history and history[0] <= now - 60:
                history.popleft()
            if len(history) >= 15:
                return JSONResponse({"detail":"Слишком много попыток. Подождите минуту."}, 429)
            history.append(now)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:"
    )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response
