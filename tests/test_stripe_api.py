"""Stripe HTTP client: User-Agent and secret-free logs."""

from __future__ import annotations

import io
import logging
import urllib.error
import urllib.request
from email.message import Message

import pytest

from stone_estimator.config import Settings
from stone_estimator.stripe_api import STRIPE_API, StripeRequestError, stripe_request

USER_AGENT = "inchquote-stone-estimator/1.0"
SECRET_KEY = "sk_test_secret_key"
CUSTOMER_EMAIL = "owner@example.com"


class _Response:
    def __init__(self, body: bytes) -> None:
        self.status = 200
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
    return Settings(environment="test", stripe_secret_key=SECRET_KEY)


def test_stripe_request_sets_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[urllib.request.Request] = []

    def fake_urlopen(request: urllib.request.Request, timeout: float | None = None) -> _Response:
        del timeout
        captured.append(request)
        return _Response(b'{"url":"https://checkout.stripe.com/c/pay/cs_test"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("stone_estimator.stripe_api._request_override", None)
    payload = stripe_request(
        _settings(),
        "POST",
        "/checkout/sessions",
        {"customer_email": CUSTOMER_EMAIL, "mode": "subscription"},
    )

    assert payload["url"] == "https://checkout.stripe.com/c/pay/cs_test"
    assert len(captured) == 1
    request = captured[0]
    assert request.full_url == STRIPE_API + "/checkout/sessions"
    assert request.get_method() == "POST"
    user_agent = _header(request, "User-Agent")
    assert user_agent == USER_AGENT
    assert user_agent
    assert not user_agent.lower().startswith("python-urllib")
    assert _header(request, "Authorization") == f"Bearer {SECRET_KEY}"
    body = request.data.decode("utf-8")
    assert "customer_email=owner%40example.com" in body


def test_stripe_request_failure_log_omits_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: float | None = None) -> _Response:
        del request, timeout
        raise urllib.error.HTTPError(
            STRIPE_API + "/checkout/sessions",
            403,
            "Forbidden",
            Message(),
            io.BytesIO(b'{"error":{"message":"blocked"}}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("stone_estimator.stripe_api._request_override", None)
    # Alembic's fileConfig disables loggers that already exist.
    logging.getLogger("stone_estimator.stripe_api").disabled = False
    with caplog.at_level("ERROR"), pytest.raises(StripeRequestError):
        stripe_request(
            _settings(),
            "POST",
            "/checkout/sessions",
            {"customer_email": CUSTOMER_EMAIL},
        )

    assert "status 403" in caplog.text
    assert SECRET_KEY not in caplog.text
    assert CUSTOMER_EMAIL not in caplog.text
