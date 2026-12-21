"""Security headers, cache policy, CSRF, body bounds, and cookie flags."""

import pytest
from fastapi.testclient import TestClient

from stone_estimator.config import Settings, get_settings
from stone_estimator.main import create_app
from stone_estimator.security import CONTENT_SECURITY_POLICY, MAX_REQUEST_BYTES
from tests.conftest import DATA_DIR
from tests.test_shop_login import ORIGIN, PASSWORD, shop  # noqa: F401
from tests.test_web import _form


def _client(**settings: object) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=DATA_DIR, **settings)
    return TestClient(app)


def _assert_security_headers(
    response, *, referrer_policy: str = "strict-origin-when-cross-origin"
) -> None:
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == referrer_policy
    assert "camera=()" in response.headers["permissions-policy"]
    assert "microphone=()" in response.headers["permissions-policy"]
    assert "geolocation=()" in response.headers["permissions-policy"]
    csp = response.headers["content-security-policy"]
    assert csp == CONTENT_SECURITY_POLICY
    assert "script-src 'self'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "frame-ancestors 'none'" in csp


def test_security_headers_are_set_on_html_and_api() -> None:
    client = _client()
    for path in ("/", "/estimate", "/login", "/privacy", "/health"):
        response = client.get(path)
        assert response.status_code in {200, 303}
        _assert_security_headers(response)
    css = client.get("/static/app.css")
    script = client.get("/static/estimate.js")
    assert css.status_code == 200
    assert script.status_code == 200
    _assert_security_headers(css)
    _assert_security_headers(script)


def test_hsts_is_set_on_https_and_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = _client().get("/health")
    assert "strict-transport-security" not in plain.headers
    https = _client().get("/health", headers={"X-Forwarded-Proto": "https"})
    assert https.headers["strict-transport-security"].startswith("max-age=31536000")
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.setenv("STONE_ESTIMATOR_SESSION_SECRET", "production-hardening-test-secret")
    get_settings.cache_clear()
    try:
        hosted = TestClient(create_app()).get("/health")
    finally:
        get_settings.cache_clear()
    assert hosted.headers["strict-transport-security"].startswith("max-age=31536000")


def test_password_reset_pages_hide_the_token_from_referrers() -> None:
    client = _client()
    forgot = client.get("/forgot-password")
    reset = client.get("/reset-password")
    assert forgot.status_code == 200
    assert reset.status_code == 400
    _assert_security_headers(forgot, referrer_policy="no-referrer")
    _assert_security_headers(reset, referrer_policy="no-referrer")
    assert forgot.headers["cache-control"] == "no-store"
    assert reset.headers["cache-control"] == "no-store"


def test_auth_and_quote_routes_are_not_cached(shop) -> None:  # noqa: F811
    client, _keys = shop
    login = client.get("/login")
    assert login.headers["cache-control"] == "no-store"
    forgot = client.get("/forgot-password")
    assert forgot.headers["cache-control"] == "no-store"
    denied = client.get("/quotes", follow_redirects=False)
    assert denied.headers["cache-control"] == "no-store"
    api = client.get("/v1/quotes")
    assert api.status_code == 401
    assert api.headers["cache-control"] == "no-store"


def test_estimate_post_requires_same_origin() -> None:
    client = _client()
    blocked = client.post("/estimate", data=_form())
    assert blocked.status_code == 403
    assert "cross-site" in blocked.text.lower()
    foreign = client.post("/estimate", data=_form(), headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    allowed = client.post("/estimate", data=_form(), headers={"Origin": "http://testserver"})
    assert allowed.status_code == 200


def test_oversized_request_body_is_rejected() -> None:
    client = _client()
    response = client.post(
        "/v1/estimate/check",
        content=b"{}",
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(MAX_REQUEST_BYTES + 1),
        },
    )
    assert response.status_code == 413
    assert "too large" in response.json()["detail"].lower()
    assert "traceback" not in response.text.lower()


def test_error_responses_do_not_leak_internals() -> None:
    client = _client()
    missing = client.get("/v1/quotes/999")
    assert missing.status_code == 401
    assert "traceback" not in missing.text.lower()
    assert "sqlite" not in missing.text.lower()
    assert "/agent/" not in missing.text
    bad = client.post("/v1/estimate/check", json={"tenant_id": "example"})
    assert bad.status_code == 422
    assert "traceback" not in bad.text.lower()
    assert "stone_estimator" not in bad.text


def test_session_cookie_flags_in_production(shop, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    client, _keys = shop
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.setenv("STONE_ESTIMATOR_SESSION_SECRET", "production-hardening-test-secret")
    get_settings.cache_clear()
    try:
        logged_in = client.post(
            "/login",
            data={"email": "owner@example.com", "password": PASSWORD, "next": "/quotes"},
            headers=ORIGIN,
            follow_redirects=False,
        )
    finally:
        get_settings.cache_clear()
    assert logged_in.status_code == 303
    cookie = logged_in.headers.get("set-cookie", "")
    assert "HttpOnly" in cookie
    assert "samesite=lax" in cookie.lower()
    assert "Secure" in cookie
