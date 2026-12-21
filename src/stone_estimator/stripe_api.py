"""Stripe REST calls and webhook signature checks using the standard library.

The official Stripe SDK is not a dependency, which keeps the Vercel bundle
small. Secrets, price ids, and webhook secrets come only from settings.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from stone_estimator.config import Settings

logger = logging.getLogger(__name__)

STRIPE_API = "https://api.stripe.com/v1"
REQUEST_TIMEOUT_SECONDS = 15
SIGNATURE_TOLERANCE_SECONDS = 300
# Cloudflare and other WAFs reject Python-urllib's default User-Agent.
HTTP_USER_AGENT = "inchquote-stone-estimator/1.0"

StripeRequest = Callable[[str, str, dict[str, str] | None], dict[str, Any]]

_request_override: StripeRequest | None = None


class StripeNotConfigured(Exception):
    """Raised when Checkout or the portal is requested without Stripe settings."""


class StripeRequestError(Exception):
    """Raised when Stripe rejects or cannot complete a request."""


class StripeSignatureError(Exception):
    """Raised when a webhook signature is missing or invalid."""


def set_stripe_request(handler: StripeRequest | None) -> None:
    """Install a test double. ``None`` restores the live HTTPS client."""
    global _request_override
    _request_override = handler


def stripe_configured(settings: Settings) -> bool:
    return bool(
        settings.stripe_secret_key
        and settings.stripe_pro_price_id
        and settings.stripe_pass_price_id
    )


def checkout_price_id(settings: Settings, offer: str) -> str:
    if offer == "pro":
        price_id = settings.stripe_pro_price_id
    elif offer == "pass":
        price_id = settings.stripe_pass_price_id
    else:
        raise ValueError("unknown billing offer")
    if not price_id:
        raise StripeNotConfigured("Billing not configured yet.")
    return price_id


def create_checkout_session(
    settings: Settings,
    *,
    price_id: str,
    mode: str,
    tenant_id: str,
    email: str,
    customer_id: str | None,
    success_url: str,
    cancel_url: str,
    offer: str,
) -> str:
    fields = {
        "mode": mode,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": tenant_id,
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "metadata[tenant_id]": tenant_id,
        "metadata[offer]": offer,
    }
    if customer_id:
        fields["customer"] = customer_id
    else:
        fields["customer_email"] = email
    if mode == "subscription":
        fields["subscription_data[metadata][tenant_id]"] = tenant_id
    payload = stripe_request(settings, "POST", "/checkout/sessions", fields)
    url = payload.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise StripeRequestError("Stripe did not return a checkout URL.")
    return url


def create_portal_session(settings: Settings, *, customer_id: str, return_url: str) -> str:
    payload = stripe_request(
        settings,
        "POST",
        "/billing_portal/sessions",
        {"customer": customer_id, "return_url": return_url},
    )
    url = payload.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise StripeRequestError("Stripe did not return a portal URL.")
    return url


def verify_webhook_signature(
    payload: bytes, header: str | None, secret: str | None, *, now: int | None = None
) -> dict[str, Any]:
    if not secret or not header or not header.strip():
        raise StripeSignatureError("missing signature")
    timestamp, signatures = _parse_signature_header(header)
    if timestamp is None or not signatures:
        raise StripeSignatureError("invalid signature")
    moment = int(time.time() if now is None else now)
    if abs(moment - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        raise StripeSignatureError("invalid signature")
    signed = f"{timestamp}.".encode("ascii") + payload
    expected = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise StripeSignatureError("invalid signature")
    try:
        event = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StripeSignatureError("invalid payload") from exc
    if not isinstance(event, dict):
        raise StripeSignatureError("invalid payload")
    return event


def stripe_request(
    settings: Settings, method: str, path: str, fields: dict[str, str] | None
) -> dict[str, Any]:
    if _request_override is not None:
        return _request_override(method, path, fields)
    secret = settings.stripe_secret_key
    if not secret:
        raise StripeNotConfigured("Billing not configured yet.")
    body = None if fields is None else urllib.parse.urlencode(fields).encode("utf-8")
    request = urllib.request.Request(
        STRIPE_API + path,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": HTTP_USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        logger.error("stripe request failed with status %s", exc.code)
        raise StripeRequestError("Stripe could not start that billing session.") from exc
    except urllib.error.URLError as exc:
        logger.error("stripe request failed")
        raise StripeRequestError("Stripe could not start that billing session.") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StripeRequestError("Stripe could not start that billing session.") from exc
    if not isinstance(payload, dict):
        raise StripeRequestError("Stripe could not start that billing session.")
    return payload


def _parse_signature_header(header: str) -> tuple[int | None, list[str]]:
    timestamp: int | None = None
    signatures: list[str] = []
    for item in header.split(","):
        key, _, value = item.strip().partition("=")
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError:
                return None, []
        elif key == "v1" and value:
            signatures.append(value)
    return timestamp, signatures
