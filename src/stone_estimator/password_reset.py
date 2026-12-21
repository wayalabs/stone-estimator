"""Issue and consume hashed, single-use password reset tokens.

The plaintext token is generated here, hashed with SHA-256, and returned only
to the caller that sends the email. Lookups compare hashes. A missing account
and a successful send both finish without saying which happened.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from stone_estimator.config import Settings
from stone_estimator.db.models import PasswordResetTokenRow, ShopUserRow
from stone_estimator.db.session import (
    get_session_factory,
    open_login_session,
    open_reset_session,
    open_tenant_session,
)
from stone_estimator.mail import EmailDeliveryError, EmailSender, MailNotConfigured, mail_configured
from stone_estimator.passwords import hash_password, normalize_email, validate_reset_password
from stone_estimator.users import find_user_by_email

logger = logging.getLogger(__name__)

RESET_TTL = timedelta(minutes=30)
NEUTRAL_MESSAGE = "If an account exists for that email, a reset link has been sent."
INVALID_LINK = "This reset link is invalid or has expired."
TOKEN_BYTES = 32


def hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def request_password_reset(
    email: str,
    *,
    settings: Settings,
    sender: EmailSender,
    base_url: str,
) -> None:
    """Create a reset token for an active shop user and email the link.

    Unknown, disabled, and demo-blocked accounts take the same outward path
    as a real send. ``normalize_email`` still rejects a malformed address.
    """
    normalized = normalize_email(email)
    if settings.database_config_required and not mail_configured(settings):
        raise MailNotConfigured()

    factory = get_session_factory()
    user_id: int | None = None
    tenant_id: str | None = None
    to_email: str | None = None
    with open_login_session(factory, normalized) as session:
        row = find_user_by_email(session, normalized)
        if row is not None and row.is_active and not settings.demo_tenant_blocked(row.tenant_id):
            user_id = row.id
            tenant_id = row.tenant_id
            to_email = row.email
        else:
            hash_reset_token(secrets.token_urlsafe(TOKEN_BYTES))

    if user_id is None or tenant_id is None or to_email is None:
        return

    raw = secrets.token_urlsafe(TOKEN_BYTES)
    digest = hash_reset_token(raw)
    now = datetime.now(UTC)
    with open_tenant_session(factory, tenant_id) as session:
        _invalidate_unused(session, user_id, now)
        session.add(
            PasswordResetTokenRow(
                tenant_id=tenant_id,
                user_id=user_id,
                token_hash=digest,
                expires_at=now + RESET_TTL,
                used_at=None,
                created_at=now,
            )
        )

    reset_url = f"{base_url.rstrip('/')}/reset-password?token={quote(raw, safe='')}"
    try:
        sender.send_password_reset(to_email=to_email, reset_url=reset_url)
    except MailNotConfigured:
        raise
    except EmailDeliveryError:
        logger.error("password reset email delivery failed")
    except Exception:
        logger.error("password reset email delivery failed")


def reset_token_is_usable(token: str, *, settings: Settings) -> bool:
    found = _load_token(token)
    if found is None:
        return False
    _token_id, tenant_id, user_id, used_at, expires_at = found
    if used_at is not None or _aware(expires_at) <= datetime.now(UTC):
        return False
    if settings.demo_tenant_blocked(tenant_id):
        return False
    factory = get_session_factory()
    with open_tenant_session(factory, tenant_id) as session:
        user = session.scalar(
            select(ShopUserRow).where(ShopUserRow.id == user_id, ShopUserRow.tenant_id == tenant_id)
        )
        return user is not None and user.is_active


def consume_password_reset(
    token: str,
    password: str,
    confirmation: str,
    *,
    settings: Settings,
) -> None:
    """Set a new password and consume the token in one tenant transaction."""
    secret = validate_reset_password(password, confirmation)
    found = _load_token(token)
    if found is None:
        raise ValueError(INVALID_LINK)
    token_id, tenant_id, user_id, used_at, expires_at = found
    now = datetime.now(UTC)
    if used_at is not None or _aware(expires_at) <= now:
        raise ValueError(INVALID_LINK)
    if settings.demo_tenant_blocked(tenant_id):
        raise ValueError(INVALID_LINK)

    factory = get_session_factory()
    with open_tenant_session(factory, tenant_id) as session:
        row = session.scalar(
            select(PasswordResetTokenRow).where(
                PasswordResetTokenRow.id == token_id,
                PasswordResetTokenRow.tenant_id == tenant_id,
                PasswordResetTokenRow.user_id == user_id,
            )
        )
        user = session.scalar(
            select(ShopUserRow).where(ShopUserRow.id == user_id, ShopUserRow.tenant_id == tenant_id)
        )
        if (
            row is None
            or user is None
            or not user.is_active
            or row.used_at is not None
            or _aware(row.expires_at) <= now
            or row.token_hash != hash_reset_token(token.strip())
        ):
            raise ValueError(INVALID_LINK)
        user.password_hash = hash_password(secret)
        row.used_at = now
        _invalidate_unused(session, user_id, now, exclude_id=row.id)


def _load_token(token: str) -> tuple[int, str, int, datetime | None, datetime] | None:
    cleaned = token.strip()
    if not cleaned or len(cleaned) > 128:
        hash_reset_token(secrets.token_urlsafe(TOKEN_BYTES))
        return None
    digest = hash_reset_token(cleaned)
    factory = get_session_factory()
    with open_reset_session(factory, digest) as session:
        row = session.scalar(
            select(PasswordResetTokenRow).where(PasswordResetTokenRow.token_hash == digest)
        )
        if row is None:
            return None
        return (row.id, row.tenant_id, row.user_id, row.used_at, row.expires_at)


def _invalidate_unused(
    session: Session,
    user_id: int,
    now: datetime,
    *,
    exclude_id: int | None = None,
) -> None:
    stmt = (
        update(PasswordResetTokenRow)
        .where(
            PasswordResetTokenRow.user_id == user_id,
            PasswordResetTokenRow.used_at.is_(None),
        )
        .values(used_at=now)
    )
    if exclude_id is not None:
        stmt = stmt.where(PasswordResetTokenRow.id != exclude_id)
    session.execute(stmt)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
