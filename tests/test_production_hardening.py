"""Production blocks the demo tenant and stops cross-tenant price-book peeking."""

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stone_estimator.config import DEMO_TENANT_ID, Settings, get_settings
from stone_estimator.db.models import Base
from stone_estimator.db.session import (
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.main import create_app
from stone_estimator.pipeline.pricebook import PricingConfigError, load_pricebook
from stone_estimator.pipeline.render import RenderError
from stone_estimator.tenant_config import (
    ensure_tenant,
    load_tenant_pricebook,
    store_pricebook,
    tenant_brand,
)
from stone_estimator.users import create_shop_user
from tests.conftest import DATA_DIR

ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct-horse"
TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
A_BAND = "Book price for Quartz: $70.00–$75.00 per sq ft"
B_BAND = "Book price for Quartz: $80.00–$90.00 per sq ft"
EXAMPLE_BAND = "Book price for Quartz: $50.00–$60.00 per sq ft"


def _book_text(tenant_id: str, quartz_min: int, quartz_max: int) -> str:
    text = (DATA_DIR / "tenants" / "example" / "pricebook.yaml").read_text(encoding="utf-8")
    text = text.replace("tenant_id: example", f"tenant_id: {tenant_id}", 1)
    return text.replace(
        "quartz:    {thickness: 3cm, min_cents_per_sq_ft: 5000, max_cents_per_sq_ft: 6000}",
        (
            "quartz:    {thickness: 3cm, min_cents_per_sq_ft: "
            f"{quartz_min}, max_cents_per_sq_ft: {quartz_max}"
            "}"
        ),
        1,
    )


def _write_tenant(data: Path, tenant_id: str, quartz_min: int, quartz_max: int) -> None:
    dest = data / "tenants" / tenant_id
    dest.mkdir(parents=True)
    (dest / "pricebook.yaml").write_text(
        _book_text(tenant_id, quartz_min, quartz_max), encoding="utf-8"
    )
    brand = (DATA_DIR / "tenants" / "example" / "branding.yaml").read_text(encoding="utf-8")
    (dest / "branding.yaml").write_text(brand, encoding="utf-8")


def _store_books(data: Path, factory) -> None:
    for tenant_id in (TENANT_A, TENANT_B, DEMO_TENANT_ID):
        book = load_pricebook(data, tenant_id)
        with open_tenant_session(factory, tenant_id) as session:
            ensure_tenant(session, tenant_id)
            store_pricebook(session, tenant_id, book)


@pytest.fixture
def shop_books(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    _write_tenant(data, TENANT_A, 7000, 7500)
    _write_tenant(data, TENANT_B, 8000, 9000)
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    url = f"sqlite:///{tmp_path / 'harden.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data))
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("STONE_ESTIMATOR_ENVIRONMENT", raising=False)
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    _store_books(data, factory)
    with open_tenant_session(factory, TENANT_A) as session:
        create_shop_user(session, TENANT_A, "owner-a@example.com", PASSWORD)
    with open_tenant_session(factory, TENANT_B) as session:
        create_shop_user(session, TENANT_B, "owner-b@example.com", PASSWORD)
    with open_tenant_session(factory, DEMO_TENANT_ID) as session:
        create_shop_user(session, DEMO_TENANT_ID, "demo@example.com", PASSWORD)
    engine.dispose()
    yield data
    dispose_engine()
    get_settings.cache_clear()


def _client() -> TestClient:
    return TestClient(create_app())


def _https_client() -> TestClient:
    return TestClient(create_app(), base_url="https://testserver")


def _login(client: TestClient, email: str) -> None:
    response = client.post(
        "/login",
        data={"email": email, "password": PASSWORD, "next": "/estimate"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert response.status_code == 303


def _production(monkeypatch: pytest.MonkeyPatch, *, default_tenant: str) -> None:
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.setenv("STONE_ESTIMATOR_SESSION_SECRET", "production-hardening-test-secret")
    monkeypatch.setenv("STONE_ESTIMATOR_DEFAULT_TENANT", default_tenant)
    get_settings.cache_clear()


def test_local_dev_still_loads_the_example_book(shop_books) -> None:
    page = _client().get("/estimate")
    assert page.status_code == 200
    assert EXAMPLE_BAND in page.text
    assert f'name="tenant_id" value="{DEMO_TENANT_ID}"' in page.text
    selected = _client().get("/estimate", params={"tenant_id": TENANT_B})
    assert B_BAND in selected.text


def test_signed_in_estimate_ignores_another_tenants_query_and_form(shop_books) -> None:
    client = _client()
    _login(client, "owner-a@example.com")
    peeked = client.get("/estimate", params={"tenant_id": TENANT_B})
    assert peeked.status_code == 200
    assert f'name="tenant_id" value="{TENANT_A}"' in peeked.text
    assert A_BAND in peeked.text
    assert B_BAND not in peeked.text
    posted = client.post(
        "/estimate",
        data={
            "tenant_id": TENANT_B,
            "piece_length_in": "96",
            "piece_depth_in": "60",
            "material_category": "quartz",
            "thickness": "3cm",
            "installed_price": "70.00",
            "quartz_disclosure_acknowledged": "true",
        },
        headers=ORIGIN,
    )
    assert f'name="tenant_id" value="{TENANT_A}"' in posted.text
    assert B_BAND not in posted.text
    assert A_BAND in posted.text


def test_signed_out_production_cannot_load_another_tenants_book(
    shop_books, monkeypatch: pytest.MonkeyPatch
) -> None:
    _production(monkeypatch, default_tenant=TENANT_A)
    client = _client()
    landing = client.get("/")
    assert landing.status_code == 200
    assert "Quote faster. Win more jobs." in landing.text
    assert 'href="/login"' in landing.text
    assert 'href="/signup"' in landing.text
    assert A_BAND not in landing.text
    assert B_BAND not in landing.text
    home = client.get("/estimate", follow_redirects=False)
    assert home.status_code == 303
    assert home.headers["location"] == "/login?next=/estimate"
    peeked = client.get("/estimate", params={"tenant_id": TENANT_B}, follow_redirects=False)
    assert peeked.status_code == 303
    assert peeked.headers["location"] == "/login?next=/estimate"
    posted = client.post(
        "/estimate",
        data={
            "tenant_id": TENANT_B,
            "piece_length_in": "96",
            "piece_depth_in": "60",
            "material_category": "quartz",
            "thickness": "3cm",
            "installed_price": "70.00",
        },
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert posted.status_code == 303
    assert posted.headers["location"] == "/login?next=/estimate"
    assert A_BAND not in posted.text
    assert B_BAND not in posted.text
    assert "$290" not in posted.text
    assert "$120" not in posted.text


def test_production_default_example_does_not_leak_or_crash(
    shop_books, monkeypatch: pytest.MonkeyPatch
) -> None:
    _production(monkeypatch, default_tenant=DEMO_TENANT_ID)
    client = _client()
    page = client.get("/estimate", params={"tenant_id": TENANT_B}, follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/login?next=/estimate"
    assert EXAMPLE_BAND not in page.text
    assert B_BAND not in page.text
    assert A_BAND not in page.text
    login = client.get("/login")
    assert login.status_code == 200
    assert "Sign in" in login.text


def test_example_tenant_is_rejected_in_production_loaders_and_api(
    shop_books, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = shop_books
    dev = Settings(environment="development", data_dir=data)
    assert load_tenant_pricebook(dev, DEMO_TENANT_ID).tenant_id == DEMO_TENANT_ID
    _production(monkeypatch, default_tenant=TENANT_A)
    hosted = Settings(environment="production", data_dir=data)
    assert hosted.database_config_required
    with pytest.raises(PricingConfigError, match="no price book"):
        load_tenant_pricebook(hosted, DEMO_TENANT_ID)
    with (
        pytest.raises(RenderError, match="no branding config"),
        tenant_brand(hosted, DEMO_TENANT_ID),
    ):
        pass
    client = _client()
    blocked = client.post(
        "/v1/estimate/check",
        json={
            "tenant_id": DEMO_TENANT_ID,
            "customer": {"name": "Test Customer"},
            "project_name": "Test project",
            "project_address": "1 Example St",
            "project_state": "OH",
            "material_category": "quartz",
            "material_name": "Example White",
            "thickness": "3cm",
            "sq_ft_override": 40,
            "rate_cents_per_sq_ft": 5500,
            "quartz_disclosure_acknowledged": True,
        },
    )
    assert blocked.status_code == 404
    assert "no price book" in blocked.json()["detail"]
    signed = client.post(
        "/login",
        data={"email": "demo@example.com", "password": PASSWORD, "next": "/estimate"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert signed.status_code == 401
    estimate = client.get("/estimate", params={"tenant_id": DEMO_TENANT_ID}, follow_redirects=False)
    assert estimate.status_code == 303
    assert estimate.headers["location"] == "/login?next=/estimate"
    assert EXAMPLE_BAND not in estimate.text
    signed = _https_client()
    login = signed.post(
        "/login",
        data={"email": "owner-a@example.com", "password": PASSWORD, "next": "/estimate"},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    signed_in = signed.get("/estimate", params={"tenant_id": DEMO_TENANT_ID})
    assert signed_in.status_code == 200
    assert EXAMPLE_BAND not in signed_in.text
    assert A_BAND in signed_in.text
