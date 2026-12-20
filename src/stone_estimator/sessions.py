"""Signed shop session cookies.

The cookie is ``v1.<user_id>.<tenant_id>.<expiry>.<hmac>``. HMAC-SHA256 uses
``STONE_ESTIMATOR_SESSION_SECRET``. Production fails closed when that secret
is unset. Local development and pytest use a fixed fallback so a process
restart does not invent a new secret on every boot. The cookie is HttpOnly
and SameSite=Lax, and Secure when the request is HTTPS or the app is hosted.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from dataclasses import dataclass

from fastapi import Request, Response

from stone_estimator.config import Settings, get_settings
from stone_estimator.db.session import validate_tenant_id

COOKIE_NAME = "stone_estimator_session"
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
_DEV_FALLBACK = "dev-only-stone-estimator-session-secret"
_SCHEME = "v1"


class SessionSecretError(RuntimeError):
    """Raised when production has no session secret."""


@dataclass(frozen=True)
class SessionClaims:
    user_id: int
    tenant_id: str
    expires_at: int


def session_secret(settings: Settings | None = None) -> str:
    cfg = settings or get_settings()
    raw = (cfg.session_secret or "").strip()
    if raw:
        return raw
    if _hosted(cfg):
        raise SessionSecretError("STONE_ESTIMATOR_SESSION_SECRET is required in production")
    return _DEV_FALLBACK


def issue_session_token(
    user_id: int,
    tenant_id: str,
    *,
    now: int | None = None,
    ttl: int = SESSION_TTL_SECONDS,
    settings: Settings | None = None,
) -> str:
    tenant_id = validate_tenant_id(tenant_id)
    if user_id < 1:
        raise ValueError("user_id is required")
    expires_at = int(now if now is not None else time.time()) + ttl
    payload = f"{_SCHEME}.{user_id}.{tenant_id}.{expires_at}"
    return f"{payload}.{_sign(payload, session_secret(settings))}"


def read_session_token(
    token: str, *, now: int | None = None, settings: Settings | None = None
) -> SessionClaims | None:
    parts = token.split(".")
    if len(parts) != 5 or parts[0] != _SCHEME:
        return None
    scheme, user_raw, tenant_id, exp_raw, signature = parts
    payload = f"{scheme}.{user_raw}.{tenant_id}.{exp_raw}"
    expected = _sign(payload, session_secret(settings))
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        user_id = int(user_raw)
        expires_at = int(exp_raw)
        tenant_id = validate_tenant_id(tenant_id)
    except ValueError:
        return None
    if user_id < 1:
        return None
    moment = int(now if now is not None else time.time())
    if expires_at <= moment:
        return None
    return SessionClaims(user_id=user_id, tenant_id=tenant_id, expires_at=expires_at)


def cookie_secure(request: Request, settings: Settings | None = None) -> bool:
    cfg = settings or get_settings()
    if _hosted(cfg):
        return True
    proto = request.headers.get("x-forwarded-proto", "")
    if proto.split(",")[0].strip().lower() == "https":
        return True
    return request.url.scheme == "https"


def set_session_cookie(
    response: Response,
    request: Request,
    token: str,
    *,
    settings: Settings | None = None,
) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(request, settings),
        path="/",
    )


def clear_session_cookie(
    response: Response, request: Request, settings: Settings | None = None
) -> None:
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=cookie_secure(request, settings),
    )


def read_request_session(
    request: Request, settings: Settings | None = None
) -> SessionClaims | None:
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        return read_session_token(raw, settings=settings)
    except SessionSecretError:
        return None


def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _hosted(settings: Settings) -> bool:
    return settings.environment == "production" or bool(os.environ.get("VERCEL"))
