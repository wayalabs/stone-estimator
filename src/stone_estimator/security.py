"""HTTP security headers, cache policy, body-size bounds, and generic errors."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from stone_estimator.config import get_settings

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 256 * 1024
GENERIC_ERROR = "Something went wrong."

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self'; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=()"
HSTS_VALUE = "max-age=31536000; includeSubDomains"

_SENSITIVE_PREFIXES = (
    "/login",
    "/signup",
    "/billing",
    "/quotes",
    "/v1/quotes",
    "/forgot-password",
    "/reset-password",
)
_RESET_PREFIXES = ("/forgot-password", "/reset-password")


def _https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "")
    if proto.split(",")[0].strip().lower() == "https":
        return True
    return request.url.scheme == "https"


def _sensitive(path: str) -> bool:
    return path == "/login" or path.startswith(_SENSITIVE_PREFIXES)


def _reset_page(path: str) -> bool:
    return path.startswith(_RESET_PREFIXES)


def apply_security_headers(request: Request, response: Response) -> Response:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # Reset links carry ?token=. no-referrer keeps that query off Referer.
    if _reset_page(request.url.path):
        response.headers["Referrer-Policy"] = "no-referrer"
    else:
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = PERMISSIONS_POLICY
    response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    settings = get_settings()
    if _https(request) or settings.database_config_required:
        response.headers["Strict-Transport-Security"] = HSTS_VALUE
    if _sensitive(request.url.path):
        response.headers["Cache-Control"] = "no-store"
    return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        length = request.headers.get("content-length")
        if length is not None:
            try:
                size = int(length)
            except ValueError:
                return apply_security_headers(
                    request,
                    JSONResponse({"detail": "Request body is too large."}, status_code=413),
                )
            if size > MAX_REQUEST_BYTES:
                return apply_security_headers(
                    request,
                    JSONResponse({"detail": "Request body is too large."}, status_code=413),
                )
        response = await call_next(request)
        return apply_security_headers(request, response)


def install_security(app: FastAPI) -> None:
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> Response:
        logger.exception("unhandled error on %s", request.url.path)
        accept = request.headers.get("accept", "")
        if "text/html" in accept and "application/json" not in accept:
            response: Response = Response(GENERIC_ERROR, status_code=500, media_type="text/plain")
        else:
            response = JSONResponse({"detail": GENERIC_ERROR}, status_code=500)
        return apply_security_headers(request, response)
