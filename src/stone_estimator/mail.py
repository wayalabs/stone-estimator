"""Password-reset email via Resend's REST API.

The plaintext reset token is placed only in the message body. Logs record
delivery status, never the token, the API key, or the recipient address.
Tests replace the sender with ``set_email_sender``.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Protocol
from urllib.parse import urlparse

from stone_estimator.config import Settings

logger = logging.getLogger(__name__)

RESEND_EMAILS_URL = "https://api.resend.com/emails"
SEND_TIMEOUT_SECONDS = 5
MAIL_UNAVAILABLE = "Password reset is not available right now."
# Cloudflare rejects Python-urllib's default User-Agent with error 1010.
HTTP_USER_AGENT = "inchquote-stone-estimator/1.0"


class MailNotConfigured(Exception):
    """Raised when production cannot send reset mail."""


class EmailDeliveryError(Exception):
    """Raised when the mail provider rejects or cannot complete a send."""


class EmailSender(Protocol):
    def send_password_reset(self, *, to_email: str, reset_url: str) -> None: ...


_sender_override: EmailSender | None = None


def set_email_sender(sender: EmailSender | None) -> None:
    """Install a test double. ``None`` restores the configured sender."""
    global _sender_override
    _sender_override = sender


def mail_configured(settings: Settings) -> bool:
    return bool(settings.resend_api_key and settings.email_from)


def require_mail_ready(settings: Settings) -> None:
    """Fail closed in production when reset mail cannot be sent."""
    if settings.database_config_required and not mail_configured(settings):
        raise MailNotConfigured(MAIL_UNAVAILABLE)


def get_email_sender(settings: Settings) -> EmailSender:
    if _sender_override is not None:
        return _sender_override
    if mail_configured(settings):
        return ResendEmailSender(settings)
    return UnconfiguredEmailSender(settings)


def reset_link_base(settings: Settings, request_origin: str) -> str:
    """Public origin for the emailed reset link.

    ``STONE_ESTIMATOR_PUBLIC_BASE_URL`` wins when set. Otherwise the request
    origin is used after the same scheme/host checks CSRF applies.
    """
    if settings.public_base_url:
        return settings.public_base_url
    parsed = urlparse(request_origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("request origin is not a usable public URL")
    if parsed.username or parsed.password:
        raise ValueError("request origin is not a usable public URL")
    return f"{parsed.scheme}://{parsed.netloc}"


class UnconfiguredEmailSender:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def send_password_reset(self, *, to_email: str, reset_url: str) -> None:
        del to_email, reset_url
        if self._settings.database_config_required:
            raise MailNotConfigured(MAIL_UNAVAILABLE)
        logger.warning("password reset email skipped because mail is not configured")


class ResendEmailSender:
    def __init__(self, settings: Settings) -> None:
        api_key = settings.resend_api_key
        email_from = settings.email_from
        if not api_key or not email_from:
            raise MailNotConfigured(MAIL_UNAVAILABLE)
        self._api_key = api_key
        self._email_from = email_from
        self._app_name = settings.app_name

    def send_password_reset(self, *, to_email: str, reset_url: str) -> None:
        payload = {
            "from": self._email_from,
            "to": [to_email],
            "subject": f"Reset your {self._app_name} password",
            "text": (
                f"Use this link to choose a new {self._app_name} password. "
                "It expires in 30 minutes and can be used once.\n\n"
                f"{reset_url}\n\n"
                "If you did not ask for a reset, you can ignore this email."
            ),
        }
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            RESEND_EMAILS_URL,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": HTTP_USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=SEND_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", 200)
                if status >= 400:
                    logger.error("password reset email delivery failed status=%s", status)
                    raise EmailDeliveryError("password reset email delivery failed")
        except EmailDeliveryError:
            raise
        except urllib.error.HTTPError as exc:
            logger.error("password reset email delivery failed status=%s", exc.code)
            raise EmailDeliveryError("password reset email delivery failed") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            logger.error("password reset email delivery failed")
            raise EmailDeliveryError("password reset email delivery failed") from None
