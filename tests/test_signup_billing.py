"""Self-serve signup, billing gate, quote credits, and Stripe webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from stone_estimator.config import get_settings
from stone_estimator.db import (
    Base,
    create_tenant,
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.db.models import ShopUserRow, TenantBillingRow, TenantPricebookRow
from stone_estimator.main import create_app
from stone_estimator.stripe_api import set_stripe_request
from tests.conftest import DATA_DIR, REPO_ROOT

ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct-horse"
WEBHOOK_SECRET = "whsec_test_secret"


def _payload(tenant_id: str) -> dict:
    return {
        "tenant_id": tenant_id,
        "customer": {"name": "Test Customer"},
        "project_name": "Test project",
        "project_address": "1 Example St",
        "project_state": "OH",
        "quote_date": "2026-11-17",
        "material_category": "quartz",
        "material_name": "Example White",
        "thickness": "3cm",
        "sq_ft_override": 40,
        "rate_cents_per_sq_ft": 5500,
        "addons": {"kitchen_sink_cutout": 1},
        "quartz_disclosure_acknowledged": True,
    }


def _sign(payload: bytes, secret: str = WEBHOOK_SECRET, timestamp: int | None = None) -> str:
    moment = int(time.time() if timestamp is None else timestamp)
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{moment}.".encode("ascii") + payload,
        hashlib.sha256,
    ).hexdigest()
    return f"t={moment},v1={digest}"


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    shutil.copytree(DATA_DIR / "starter", data / "starter")
    url = f"sqlite:///{tmp_path / 'signup.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data))
    monkeypatch.setenv("STONE_ESTIMATOR_STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    app = create_app()
    with TestClient(app) as client:
        yield client
    set_stripe_request(None)
    dispose_engine()
    get_settings.cache_clear()


def _signup(client: TestClient, email: str = "owner@newshop.example", **overrides):
    data = {
        "shop_name": "North Ridge Stone",
        "email": email,
        "password": PASSWORD,
        "password_confirm": PASSWORD,
    }
    data.update(overrides)
    return client.post("/signup", data=data, headers=ORIGIN, follow_redirects=False)


def test_login_links_to_signup(shop) -> None:
    page = shop.get("/login")
    assert page.status_code == 200
    assert 'href="/signup"' in page.text
    assert "Create account / Sign up" in page.text
    assert "Forgot password?" in page.text
    assert "focused-shell" in page.text
    assert "inchquote-lockup-dark.svg" in page.text
    form = shop.get("/signup")
    assert form.status_code == 200
    assert "Shop Name" in form.text
    assert "Work Email" in form.text
    assert "Confirm password" in form.text
    assert "Account" in form.text
    assert "Plan" in form.text
    assert "Quote" in form.text
    assert "focused-shell" in form.text
    prefilled = shop.get(
        "/signup",
        params={"shop_name": "North Ridge Stone", "email": "owner@newshop.example"},
    )
    assert prefilled.status_code == 200
    assert 'value="North Ridge Stone"' in prefilled.text
    assert 'value="owner@newshop.example"' in prefilled.text
    login_next = shop.get("/login", params={"next": "/quotes"})
    assert login_next.status_code == 200
    assert 'name="next" value="/quotes"' in login_next.text


def test_signup_creates_shop_and_redirects_to_billing(shop) -> None:
    created = _signup(shop)
    assert created.status_code == 303
    assert created.headers["location"] == "/billing"
    assert created.cookies.get("stone_estimator_session")

    billing = shop.get("/billing")
    assert billing.status_code == 200
    assert "Shop Pro — $29/month" in billing.text
    assert "Single-Quote Pass — $4.99 one-time" in billing.text
    assert "Billing not configured yet." in billing.text
    assert "Pick your plan" in billing.text
    assert "focused-shell" in billing.text
    assert "Account" in billing.text
    assert "Plan" in billing.text
    assert "Quote" in billing.text

    factory = make_session_factory(make_engine(str(get_settings().database_url)))
    with factory() as session:
        user = session.scalar(
            select(ShopUserRow).where(ShopUserRow.email == "owner@newshop.example")
        )
        assert user is not None
        assert user.tenant_id.startswith("shop_")
        assert user.password_hash.startswith("scrypt$")
        billing_row = session.get(TenantBillingRow, user.tenant_id)
        assert billing_row is not None
        assert billing_row.plan_status == "free"
        assert billing_row.quote_credits == 0
        book = session.scalar(
            select(TenantPricebookRow).where(TenantPricebookRow.tenant_id == user.tenant_id)
        )
        assert book is not None
        materials = book.payload["price_lists"][0]["materials"]
        assert set(materials) >= {"granite", "quartz", "quartzite", "marble"}
        dumped = json.dumps(book.payload).lower()
        assert book.payload.get("cost_plus") is None
        assert "corian" not in dumped


def test_signup_rejects_short_password_and_duplicate_email(shop) -> None:
    short = _signup(shop, password="short", password_confirm="short")
    assert short.status_code == 422
    assert "10 characters" in short.text

    first = _signup(shop, email="dup@newshop.example")
    assert first.status_code == 303
    shop.post("/logout", headers=ORIGIN)
    duplicate = _signup(shop, email="Dup@newshop.example", shop_name="Other Shop")
    assert duplicate.status_code == 422
    assert "already in use" in duplicate.text
    assert "North Ridge" not in duplicate.text


def test_billing_gate_and_credit_decrement(shop) -> None:
    created = _signup(shop)
    assert created.status_code == 303
    factory = make_session_factory(make_engine(str(get_settings().database_url)))
    with factory() as session:
        user = session.scalar(select(ShopUserRow))
        assert user is not None
        tenant_id = user.tenant_id

    blocked = shop.post("/v1/quotes", json=_payload(tenant_id), headers=ORIGIN)
    assert blocked.status_code == 402
    assert "$29/month" in blocked.json()["detail"]
    assert "$4.99" in blocked.json()["detail"]

    estimate = shop.post(
        "/estimate",
        data={"tenant_id": tenant_id, "material_category": "quartz"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert estimate.status_code == 303
    assert estimate.headers["location"] == "/billing?needed=1"

    quotes = shop.get("/quotes")
    assert quotes.status_code == 200

    event = {
        "id": "evt_pass_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "customer": "cus_pass_1",
                "client_reference_id": tenant_id,
                "metadata": {"tenant_id": tenant_id, "offer": "pass"},
            }
        },
    }
    payload = json.dumps(event).encode("utf-8")
    credited = shop.post(
        "/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": _sign(payload), "Content-Type": "application/json"},
    )
    assert credited.status_code == 200

    saved = shop.post("/v1/quotes", json=_payload(tenant_id), headers=ORIGIN)
    assert saved.status_code == 201
    quote_id = saved.json()["id"]

    again = shop.post("/v1/quotes", json=_payload(tenant_id), headers=ORIGIN)
    assert again.status_code == 402

    fetched = shop.get(f"/v1/quotes/{quote_id}")
    assert fetched.status_code == 200
    pdf = shop.get(f"/v1/quotes/{quote_id}/pdf?draft=true")
    assert pdf.status_code == 200

    with factory() as session:
        row = session.get(TenantBillingRow, tenant_id)
        assert row is not None
        assert row.quote_credits == 0


def test_checkout_session_creation_is_mocked(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STONE_ESTIMATOR_STRIPE_SECRET_KEY", "sk_test_placeholder")
    monkeypatch.setenv("STONE_ESTIMATOR_STRIPE_PRO_PRICE_ID", "price_pro_test")
    monkeypatch.setenv("STONE_ESTIMATOR_STRIPE_PASS_PRICE_ID", "price_pass_test")
    get_settings.cache_clear()
    calls: list[tuple[str, str, dict[str, str] | None]] = []

    def fake_stripe(method: str, path: str, fields: dict[str, str] | None) -> dict:
        calls.append((method, path, fields))
        return {"url": "https://checkout.stripe.com/c/pay/cs_test_123"}

    set_stripe_request(fake_stripe)
    created = _signup(shop)
    assert created.status_code == 303
    started = shop.post(
        "/billing/checkout",
        data={"offer": "pro"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert started.status_code == 303
    assert started.headers["location"] == "https://checkout.stripe.com/c/pay/cs_test_123"
    assert calls
    method, path, fields = calls[0]
    assert method == "POST"
    assert path == "/checkout/sessions"
    assert fields is not None
    assert fields["mode"] == "subscription"
    assert fields["line_items[0][price]"] == "price_pro_test"
    assert "sk_test" not in json.dumps(fields)


def test_webhook_rejects_bad_signature_and_is_idempotent(shop) -> None:
    created = _signup(shop)
    assert created.status_code == 303
    factory = make_session_factory(make_engine(str(get_settings().database_url)))
    with factory() as session:
        tenant_id = session.scalar(select(ShopUserRow.tenant_id))
    event = {
        "id": "evt_sub_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "subscription",
                "customer": "cus_sub_1",
                "subscription": "sub_1",
                "metadata": {"tenant_id": tenant_id},
            }
        },
    }
    payload = json.dumps(event).encode("utf-8")
    missing = shop.post("/webhooks/stripe", content=payload)
    assert missing.status_code == 400
    bad = shop.post(
        "/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": "t=1,v1=deadbeef"},
    )
    assert bad.status_code == 400

    headers = {"Stripe-Signature": _sign(payload), "Content-Type": "application/json"}
    first = shop.post("/webhooks/stripe", content=payload, headers=headers)
    second = shop.post("/webhooks/stripe", content=payload, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    with factory() as session:
        row = session.get(TenantBillingRow, tenant_id)
        assert row is not None
        assert row.plan_status == "pro"
        assert row.stripe_customer_id == "cus_sub_1"
        assert row.stripe_subscription_id == "sub_1"

    updated = {
        "id": "evt_sub_upd",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": "sub_1",
                "customer": "cus_sub_1",
                "status": "past_due",
                "current_period_end": 1_800_000_000,
            }
        },
    }
    updated_payload = json.dumps(updated).encode("utf-8")
    synced = shop.post(
        "/webhooks/stripe",
        content=updated_payload,
        headers={"Stripe-Signature": _sign(updated_payload)},
    )
    assert synced.status_code == 200
    with factory() as session:
        row = session.get(TenantBillingRow, tenant_id)
        assert row is not None
        assert row.plan_status == "past_due"

    deleted = {
        "id": "evt_sub_del",
        "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_1", "customer": "cus_sub_1", "status": "canceled"}},
    }
    deleted_payload = json.dumps(deleted).encode("utf-8")
    canceled = shop.post(
        "/webhooks/stripe",
        content=deleted_payload,
        headers={"Stripe-Signature": _sign(deleted_payload)},
    )
    assert canceled.status_code == 200
    with factory() as session:
        row = session.get(TenantBillingRow, tenant_id)
        assert row is not None
        assert row.plan_status == "canceled"


def test_duplicate_pass_delivery_does_not_double_credit(shop) -> None:
    _signup(shop)
    factory = make_session_factory(make_engine(str(get_settings().database_url)))
    with factory() as session:
        tenant_id = session.scalar(select(ShopUserRow.tenant_id))
    event = {
        "id": "evt_pass_dup",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "customer": "cus_dup",
                "metadata": {"tenant_id": tenant_id},
            }
        },
    }
    payload = json.dumps(event).encode("utf-8")
    headers = {"Stripe-Signature": _sign(payload)}
    assert shop.post("/webhooks/stripe", content=payload, headers=headers).status_code == 200
    assert shop.post("/webhooks/stripe", content=payload, headers=headers).status_code == 200
    with factory() as session:
        row = session.get(TenantBillingRow, tenant_id)
        assert row is not None
        assert row.quote_credits == 1


def test_grandfathered_tenant_is_not_downgraded(shop) -> None:
    engine = make_engine(str(get_settings().database_url))
    factory = make_session_factory(engine)
    now = datetime.now(UTC)
    with open_tenant_session(factory, "t001") as session:
        create_tenant(session, "t001", "t001")
        session.add(
            TenantBillingRow(
                tenant_id="t001",
                plan_status="grandfathered",
                quote_credits=0,
                stripe_customer_id="cus_keep",
                stripe_subscription_id="sub_keep",
                created_at=now,
                updated_at=now,
            )
        )
    event = {
        "id": "evt_keep",
        "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_keep", "customer": "cus_keep", "status": "canceled"}},
    }
    payload = json.dumps(event).encode("utf-8")
    response = shop.post(
        "/webhooks/stripe",
        content=payload,
        headers={"Stripe-Signature": _sign(payload)},
    )
    assert response.status_code == 200
    with open_tenant_session(factory, "t001") as session:
        row = session.get(TenantBillingRow, "t001")
        assert row is not None
        assert row.plan_status == "grandfathered"
    engine.dispose()


def test_migration_grandfathers_t001(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'bill.db'}"
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "c9e4a1b70d28")
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (id, name, created_at) "
                "VALUES ('t001', 't001', CURRENT_TIMESTAMP)"
            )
        )
    command.upgrade(cfg, "head")
    upgraded = make_engine(url)
    tables = set(inspect(upgraded).get_table_names())
    assert "tenant_billing" in tables
    with upgraded.connect() as conn:
        status = conn.execute(
            text("SELECT plan_status FROM tenant_billing WHERE tenant_id = 't001'")
        ).scalar_one()
    assert status == "grandfathered"
    engine.dispose()
    upgraded.dispose()
