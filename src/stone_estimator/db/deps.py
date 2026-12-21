"""Request-scoped database sessions, each bound to one tenant."""

import hmac
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.exc import ArgumentError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from stone_estimator.config import DEMO_TENANT_ID, get_settings
from stone_estimator.db.session import (
    get_session_factory,
    open_tenant_session,
    validate_tenant_id,
)

# Shown instead of a server error when quote routes cannot open the database.
# The message is fixed so connection strings, paths, and driver errors stay out
# of the response.
DATABASE_UNAVAILABLE_DETAIL = (
    "Quotes can't be saved right now because the database isn't available. "
    "You can still run an estimate on this page."
)

_DB_SETUP_ERRORS = (OperationalError, ProgrammingError, InterfaceError, ArgumentError)


def tenant_id_from_request(request: Request) -> str:
    raw = request.headers.get("X-Tenant-Id")
    if raw is None or raw.strip() == "":
        raise HTTPException(status_code=400, detail="X-Tenant-Id header is required")
    try:
        return validate_tenant_id(raw.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def raise_if_database_unavailable(exc: BaseException) -> None:
    """Turn a missing or unusable database into a 503 with a fixed message.

    The original error can name a path or a server. It is not copied into the
    response. Callers still raise unrelated exceptions unchanged.
    """
    if isinstance(exc, _DB_SETUP_ERRORS):
        raise HTTPException(status_code=503, detail=DATABASE_UNAVAILABLE_DETAIL) from exc
    if isinstance(exc, RuntimeError):
        text = str(exc).lower()
        unavailable = ("postgres", "database", "alembic", "row level", "row-level")
        if any(word in text for word in unavailable):
            raise HTTPException(status_code=503, detail=DATABASE_UNAVAILABLE_DETAIL) from exc


def get_db(
    tenant_id: Annotated[str, Depends(tenant_id_from_request)],
) -> Iterator[Session]:
    """Yield a transaction bound to the request's tenant.

    ``GET /health`` and ``POST /v1/estimate/check`` do not use this. Quote routes
    use ``require_api_key``, which binds the tenant taken from the API key.
    """
    try:
        factory = get_session_factory()
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    try:
        with open_tenant_session(factory, tenant_id) as session:
            yield session
    except HTTPException:
        raise
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise


@dataclass
class TenantContext:
    tenant_id: str
    session: Session
    api_key_id: int | None = None
    user_id: int | None = None
    via_cookie: bool = False


def optional_api_key(request: Request) -> Iterator[TenantContext | None]:
    """Anonymous when ``X-API-Key`` is absent; otherwise the key has to be valid.

    A key that is present but wrong is a 401, never a quiet downgrade to anonymous.
    """
    if request.headers.get("X-API-Key") is None:
        yield None
        return
    yield from require_api_key(request)


def require_quote_auth(request: Request) -> Iterator[TenantContext]:
    """Accept a shop session cookie or ``X-API-Key``.

    A present but invalid API key is 401 and does not fall back to the cookie.
    Cookie-authenticated writes also have to come from this site.
    """
    if request.headers.get("X-API-Key") is not None:
        yield from require_api_key(request)
        return
    yield from require_shop_session(request)


def require_shop_session(request: Request) -> Iterator[TenantContext]:
    """Bind the tenant from a signed shop session and confirm the user is active."""
    from stone_estimator.csrf import enforce_same_origin
    from stone_estimator.sessions import SessionSecretError, read_request_session
    from stone_estimator.users import find_active_user

    try:
        claims = read_request_session(request)
    except SessionSecretError as exc:
        raise HTTPException(status_code=503, detail="Sign-in is not configured.") from exc
    if claims is None:
        raise HTTPException(status_code=401, detail="invalid API key")
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        enforce_same_origin(request)
    try:
        factory = get_session_factory()
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    try:
        with open_tenant_session(factory, claims.tenant_id) as session:
            user = find_active_user(session, claims.user_id, claims.tenant_id)
            if user is None:
                raise HTTPException(status_code=401, detail="invalid API key")
            if get_settings().demo_tenant_blocked(claims.tenant_id):
                raise HTTPException(
                    status_code=404, detail=f"no price book for tenant {DEMO_TENANT_ID!r}"
                )
            yield TenantContext(
                tenant_id=claims.tenant_id,
                session=session,
                user_id=user.id,
                via_cookie=True,
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise


def require_api_key(request: Request) -> Iterator[TenantContext]:
    """Resolve ``X-API-Key`` to a tenant and bind that tenant for the transaction.

    A missing, malformed, unknown, or revoked key is the same 401. The plaintext
    key is not logged.
    """
    # Imported here so `python -m stone_estimator.keys` can load. keys imports
    # the db package, and this module is imported while that package loads.
    from stone_estimator.keys import find_active_key, parse_api_key, remember_configured_key

    raw = request.headers.get("X-API-Key")
    if raw is None or not raw.strip():
        raise HTTPException(status_code=401, detail="invalid API key")
    token = raw.strip()
    tenant_id = parse_api_key(token)
    if tenant_id is None:
        raise HTTPException(status_code=401, detail="invalid API key")
    configured = get_settings().api_key
    try:
        factory = get_session_factory()
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
    try:
        with open_tenant_session(factory, tenant_id) as session:
            if configured is not None and hmac.compare_digest(token.encode(), configured.encode()):
                remember_configured_key(session, token)
            key = find_active_key(session, token)
            if key is None:
                raise HTTPException(status_code=401, detail="invalid API key")
            if get_settings().demo_tenant_blocked(tenant_id):
                raise HTTPException(
                    status_code=404, detail=f"no price book for tenant {DEMO_TENANT_ID!r}"
                )
            yield TenantContext(tenant_id=tenant_id, api_key_id=key.id, session=session)
    except HTTPException:
        raise
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise
