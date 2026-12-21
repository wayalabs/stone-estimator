"""Resend password-reset HTTP client: User-Agent and secret-free logs."""

from __future__ import annotations

import io
import json
import logging
import urllib.error
import urllib.request
from email.message import Message

import pytest

from stone_estimator.config import Settings
from stone_estimator.mail import (
    RESEND_EMAILS_URL,
    EmailDeliveryError,
    ResendEmailSender,
)

USER_AGENT = "inchquote-stone-estimator/1.0"
API_KEY = "re_test_secret_key"
RECIPIENT = "owner@example.com"
RESET_URL = "https://example.com/reset-password?token=reset-token-value"


class _Response:
    def __init__(self, status: int = 200, body: bytes = b"{}") -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _header(request: urllib.request.Request, name: str) -> str | None:
    wanted = name.lower()
    for key, value in request.header_items():
        if key.lower() == wanted:
            return value
    return None


def _settings() -> Settings:
    return Settings(
        environment="test",
        resend_api_key=API_KEY,
        email_from="Inchquote <no-reply@example.com>",
        app_name="Inchquote",
    )


def test_password_reset_request_sets_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[urllib.request.Request] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float | None = None) -> _Response:
        del timeout
        captured.append(request)
        return _Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ResendEmailSender(_settings()).send_password_reset(to_email=RECIPIENT, reset_url=RESET_URL)

    assert len(captured) == 1
    request = captured[0]
    assert request.full_url == RESEND_EMAILS_URL
    assert request.get_method() == "POST"
    user_agent = _header(request, "User-Agent")
    assert user_agent == USER_AGENT
    assert user_agent
    assert not user_agent.lower().startswith("python-urllib")
    payload = json.loads(request.data.decode("utf-8"))
    assert payload["to"] == [RECIPIENT]
    assert RESET_URL in payload["text"]


def test_password_reset_failure_log_omits_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: float | None = None) -> _Response:
        del request, timeout
        raise urllib.error.HTTPError(
            RESEND_EMAILS_URL,
            403,
            "Forbidden",
            Message(),
            io.BytesIO(b'{"message":"blocked"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    # Alembic's fileConfig disables loggers that already exist.
    logging.getLogger("stone_estimator.mail").disabled = False
    with caplog.at_level("ERROR"), pytest.raises(EmailDeliveryError):
        ResendEmailSender(_settings()).send_password_reset(to_email=RECIPIENT, reset_url=RESET_URL)

    assert "status=403" in caplog.text
    assert API_KEY not in caplog.text
    assert RECIPIENT not in caplog.text
    assert "reset-token-value" not in caplog.text
