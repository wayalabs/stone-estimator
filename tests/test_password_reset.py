"""Forgot-password and reset-password: no enumeration, hashed tokens, CSRF."""

from __future__ import annotations

import hashlib
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from stone_estimator.config import get_settings
from stone_estimator.db.models import Base, PasswordResetTokenRow, ShopUserRow
from stone_estimator.db.session import (
    dispose_engine,
    get_session_factory,
    make_engine,
    make_session_factory,
    open_reset_session,
    open_tenant_session,
)
from stone_estimator.mail import set_email_sender
from stone_estimator.main import create_app
from stone_estimator.password_reset import NEUTRAL_MESSAGE, hash_reset_token
from stone_estimator.passwords import verify_password
from stone_estimator.users import create_shop_user, disable_shop_user
from tests.conftest import DATA_DIR
from tests.test_shop_login import ORIGIN, PASSWORD

NEW_PASSWORD = "twelve-chars+"
RESET_FROM = "Stone Estimator <no-reply@example.com>"


class RecordingSender:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def send_password_reset(self, *, to_email: str, reset_url: str) -> None:
        self.messages.append((to_email, reset_url))


def _stage(root: Path) -> Path:
    data = root / "data"
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    book = (DATA_DIR / "tenants" / "example" / "pricebook.yaml").read_text(encoding="utf-8")
    brand = (DATA_DIR / "tenants" / "example" / "branding.yaml").read_text(encoding="utf-8")
    dest = data / "tenants" / "tenant-a"
    dest.mkdir(parents=True)
    (dest / "pricebook.yaml").write_text(
        book.replace("tenant_id: example", "tenant_id: tenant-a", 1),
        encoding="utf-8",
    )
    (dest / "branding.yaml").write_text(brand, encoding="utf-8")
    return data


@pytest.fixture
def reset_shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = _stage(tmp_path)
    url = f"sqlite:///{tmp_path / 'reset.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data_dir))
    monkeypatch.setenv("STONE_ESTIMATOR_LOGIN_RATE_LIMIT", "5")
    monkeypatch.setenv("STONE_ESTIMATOR_EMAIL_FROM", RESET_FROM)
    monkeypatch.setenv("STONE_ESTIMATOR_PUBLIC_BASE_URL", "http://testserver")
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with open_tenant_session(factory, "tenant-a") as session:
        from stone_estimator.db.repository import create_tenant

        create_tenant(session, "tenant-a", "Tenant A")
        create_shop_user(session, "tenant-a", "Owner@Example.COM", PASSWORD)
        create_shop_user(session, "tenant-a", "disabled@example.com", PASSWORD)
        disable_shop_user(session, "tenant-a", "disabled@example.com")
    engine.dispose()
    sender = RecordingSender()
    set_email_sender(sender)
    app = create_app()
    with TestClient(app) as client:
        yield client, sender
    set_email_sender(None)
    dispose_engine()
    get_settings.cache_clear()


def _token_from(url: str) -> str:
    values = parse_qs(urlparse(url).query).get("token") or []
    assert values
    return values[0]


def _request_reset(client: TestClient, email: str, **extra):
    headers = extra.pop("headers", ORIGIN)
    return client.post(
        "/forgot-password",
        data={"email": email},
        headers=headers,
        follow_redirects=False,
        **extra,
    )


def test_login_page_links_to_forgot_password(reset_shop) -> None:
    client, _sender = reset_shop
    page = client.get("/login")
    assert page.status_code == 200
    assert 'href="/forgot-password"' in page.text
    assert "Forgot password?" in page.text


def test_forgot_password_is_neutral_for_known_unknown_and_disabled(reset_shop) -> None:
    client, sender = reset_shop
    known = _request_reset(client, "owner@example.com")
    unknown = _request_reset(client, "nobody@example.com")
    disabled = _request_reset(client, "disabled@example.com")
    for response in (known, unknown, disabled):
        assert response.status_code == 200
        assert NEUTRAL_MESSAGE in response.text
        assert "owner@example.com" not in response.text.lower()
        assert "nobody@example.com" not in response.text
    assert len(sender.messages) == 1
    assert sender.messages[0][0] == "owner@example.com"
    token = _token_from(sender.messages[0][1])
    assert token
    assert token not in known.text


def test_reset_token_is_stored_hashed_and_expires_in_thirty_minutes(reset_shop) -> None:
    client, sender = reset_shop
    assert _request_reset(client, "owner@example.com").status_code == 200
    token = _token_from(sender.messages[0][1])
    digest = hash_reset_token(token)
    factory = get_session_factory()
    with open_reset_session(factory, digest) as session:
        row = session.scalar(
            select(PasswordResetTokenRow).where(PasswordResetTokenRow.token_hash == digest)
        )
        assert row is not None
        assert row.token_hash == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert token not in row.token_hash
        assert row.used_at is None
        expires = row.expires_at.replace(tzinfo=row.expires_at.tzinfo or UTC)
        created = row.created_at.replace(tzinfo=row.created_at.tzinfo or UTC)
        lifetime = expires - created
        assert timedelta(minutes=29) <= lifetime <= timedelta(minutes=31)
    db_bytes = Path(get_settings().database_url.removeprefix("sqlite:///")).read_bytes()
    assert token.encode("utf-8") not in db_bytes


def test_prior_unused_tokens_are_invalidated(reset_shop) -> None:
    client, sender = reset_shop
    assert _request_reset(client, "owner@example.com").status_code == 200
    first = _token_from(sender.messages[0][1])
    assert _request_reset(client, "owner@example.com").status_code == 200
    second = _token_from(sender.messages[1][1])
    stale = client.get(f"/reset-password?token={first}")
    assert stale.status_code == 400
    fresh = client.get(f"/reset-password?token={second}")
    assert fresh.status_code == 200
    assert 'name="token"' in fresh.text


def test_reset_updates_password_and_redirects_to_login(reset_shop) -> None:
    client, sender = reset_shop
    assert _request_reset(client, "owner@example.com").status_code == 200
    token = _token_from(sender.messages[0][1])
    form = client.get(f"/reset-password?token={token}")
    assert form.status_code == 200
    assert form.headers["referrer-policy"] == "no-referrer"
    assert form.headers["cache-control"] == "no-store"
    saved = client.post(
        "/reset-password",
        data={"token": token, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == "/login?reset=1"
    notice = client.get("/login?reset=1")
    assert "Password updated. Sign in with your new password." in notice.text

    old = client.post(
        "/login",
        data={"email": "owner@example.com", "password": PASSWORD, "next": "/quotes"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert old.status_code == 401
    new = client.post(
        "/login",
        data={"email": "owner@example.com", "password": NEW_PASSWORD, "next": "/quotes"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert new.status_code == 303

    reused = client.post(
        "/reset-password",
        data={"token": token, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert reused.status_code == 400

    factory = get_session_factory()
    with open_tenant_session(factory, "tenant-a") as session:
        user = session.scalar(select(ShopUserRow).where(ShopUserRow.email == "owner@example.com"))
        assert user is not None
        assert verify_password(NEW_PASSWORD, user.password_hash)
        leftover = list(
            session.scalars(
                select(PasswordResetTokenRow).where(PasswordResetTokenRow.used_at.is_(None))
            )
        )
        assert leftover == []


def test_reset_rejects_short_or_mismatched_passwords(reset_shop) -> None:
    client, sender = reset_shop
    assert _request_reset(client, "owner@example.com").status_code == 200
    token = _token_from(sender.messages[0][1])
    short = client.post(
        "/reset-password",
        data={"token": token, "password": "short", "password_confirm": "short"},
        headers=ORIGIN,
    )
    assert short.status_code == 422
    assert "12" in short.text
    mismatch = client.post(
        "/reset-password",
        data={
            "token": token,
            "password": NEW_PASSWORD,
            "password_confirm": "different-password",
        },
        headers=ORIGIN,
    )
    assert mismatch.status_code == 422
    assert "do not match" in mismatch.text.lower()
    still_valid = client.get(f"/reset-password?token={token}")
    assert still_valid.status_code == 200


def test_forgot_and_reset_require_same_origin_and_rate_limit(reset_shop) -> None:
    client, _sender = reset_shop
    blocked = _request_reset(
        client, "owner@example.com", headers={"Origin": "https://evil.example"}
    )
    assert blocked.status_code == 403
    last = None
    for _ in range(6):
        last = _request_reset(client, "nobody@example.com")
    assert last is not None
    assert last.status_code == 429
    assert last.headers.get("retry-after")

    reset_blocked = client.post(
        "/reset-password",
        data={"token": "x", "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD},
        headers={"Origin": "https://evil.example"},
    )
    assert reset_blocked.status_code == 403


def test_malformed_email_is_rejected_without_a_neutral_send(reset_shop) -> None:
    client, sender = reset_shop
    bad = _request_reset(client, "not-an-email")
    assert bad.status_code == 422
    assert NEUTRAL_MESSAGE not in bad.text
    assert sender.messages == []


def test_production_fails_closed_when_mail_is_unset(
    reset_shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, sender = reset_shop
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.setenv("STONE_ESTIMATOR_SESSION_SECRET", "production-reset-test-secret")
    monkeypatch.delenv("STONE_ESTIMATOR_RESEND_API_KEY", raising=False)
    monkeypatch.delenv("STONE_ESTIMATOR_EMAIL_FROM", raising=False)
    get_settings.cache_clear()
    set_email_sender(None)
    try:
        known = _request_reset(client, "owner@example.com")
        unknown = _request_reset(client, "nobody@example.com")
    finally:
        set_email_sender(sender)
        get_settings.cache_clear()
    assert known.status_code == 503
    assert unknown.status_code == 503
    assert "not available" in known.text.lower()
    assert "resend" not in known.text.lower()
    assert "api key" not in known.text.lower()
    assert sender.messages == []


def test_expired_token_cannot_reset(reset_shop) -> None:
    client, sender = reset_shop
    assert _request_reset(client, "owner@example.com").status_code == 200
    token = _token_from(sender.messages[0][1])
    digest = hash_reset_token(token)
    factory = get_session_factory()
    with open_tenant_session(factory, "tenant-a") as session:
        row = session.scalar(
            select(PasswordResetTokenRow).where(PasswordResetTokenRow.token_hash == digest)
        )
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    expired = client.get(f"/reset-password?token={token}")
    assert expired.status_code == 400
    posted = client.post(
        "/reset-password",
        data={"token": token, "password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD},
        headers=ORIGIN,
    )
    assert posted.status_code == 400
