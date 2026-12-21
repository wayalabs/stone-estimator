"""Shop login, signed sessions, CSRF, dual quote auth, and login redirects."""

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stone_estimator.config import Settings, get_settings
from stone_estimator.csrf import safe_next_path
from stone_estimator.db import (
    Base,
    create_tenant,
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.keys import issue_api_key
from stone_estimator.main import create_app
from stone_estimator.passwords import hash_password, verify_password
from stone_estimator.sessions import (
    COOKIE_NAME,
    issue_session_token,
    read_session_token,
    session_secret,
)
from stone_estimator.users import create_shop_user, disable_shop_user
from tests.conftest import DATA_DIR

ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "correct-horse"


def _payload(tenant_id: str = "tenant-a") -> dict:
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


def _stage(root: Path) -> Path:
    data = root / "data"
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    book = (DATA_DIR / "tenants" / "example" / "pricebook.yaml").read_text(encoding="utf-8")
    brand = (DATA_DIR / "tenants" / "example" / "branding.yaml").read_text(encoding="utf-8")
    for tenant_id in ("tenant-a", "tenant-b"):
        dest = data / "tenants" / tenant_id
        dest.mkdir(parents=True)
        (dest / "pricebook.yaml").write_text(
            book.replace("tenant_id: example", f"tenant_id: {tenant_id}", 1),
            encoding="utf-8",
        )
        (dest / "branding.yaml").write_text(brand, encoding="utf-8")
    return data


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = _stage(tmp_path)
    url = f"sqlite:///{tmp_path / 'shop.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data_dir))
    monkeypatch.setenv("STONE_ESTIMATOR_LOGIN_RATE_LIMIT", "5")
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    keys: dict[str, str] = {}
    with open_tenant_session(factory, "tenant-a") as session:
        create_tenant(session, "tenant-a", "Tenant A")
        create_shop_user(session, "tenant-a", "Owner@Example.COM", PASSWORD)
        _row, raw = issue_api_key(session, "tenant-a", "test")
        keys["tenant-a"] = raw
    with open_tenant_session(factory, "tenant-b") as session:
        create_tenant(session, "tenant-b", "Tenant B")
        create_shop_user(session, "tenant-b", "other@example.com", PASSWORD)
        _row, raw = issue_api_key(session, "tenant-b", "test")
        keys["tenant-b"] = raw
    engine.dispose()
    app = create_app()
    with TestClient(app) as client:
        yield client, keys
    dispose_engine()
    get_settings.cache_clear()


def _login(client: TestClient, email: str = "owner@example.com", password: str = PASSWORD, **extra):
    data = {"email": email, "password": password, "next": extra.pop("next", "/quotes")}
    headers = extra.pop("headers", ORIGIN)
    return client.post("/login", data=data, headers=headers, follow_redirects=False, **extra)


def test_password_hash_is_salted_and_verifies() -> None:
    first = hash_password(PASSWORD)
    second = hash_password(PASSWORD)
    assert first != second
    assert first.startswith("scrypt$")
    assert PASSWORD not in first
    assert verify_password(PASSWORD, first)
    assert not verify_password("wrong-password", first)
    assert not verify_password(PASSWORD, "not-a-hash")


def test_session_token_round_trip_and_rejects_tampering() -> None:
    token = issue_session_token(4, "tenant-a", now=1_700_000_000, ttl=60)
    claims = read_session_token(token, now=1_700_000_010)
    assert claims is not None
    assert claims.user_id == 4
    assert claims.tenant_id == "tenant-a"
    assert read_session_token(token, now=1_700_000_070) is None
    tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert read_session_token(tampered, now=1_700_000_010) is None


def test_production_requires_session_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.delenv("STONE_ESTIMATOR_SESSION_SECRET", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(Exception, match="SESSION_SECRET"):
            session_secret(Settings(environment="production", session_secret=None))
    finally:
        get_settings.cache_clear()


def test_safe_next_blocks_open_redirects() -> None:
    assert safe_next_path("/quotes") == "/quotes"
    assert safe_next_path("/quotes/12?draft=true") == "/quotes/12?draft=true"
    for bad in (
        "https://evil.example/phish",
        "//evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "quotes",
        "",
        None,
    ):
        assert safe_next_path(bad) == "/estimate"


def test_login_sets_cookie_and_scopes_quotes(shop) -> None:
    client, keys = shop
    denied = client.get("/v1/quotes")
    assert denied.status_code == 401

    failed = _login(client, password="wrong-password")
    assert failed.status_code == 401
    assert "incorrect" in failed.text.lower()
    assert COOKIE_NAME not in failed.cookies

    logged_in = _login(client, next="/quotes")
    assert logged_in.status_code == 303
    assert logged_in.headers["location"] == "/quotes"
    cookie = logged_in.cookies.get(COOKIE_NAME)
    assert cookie
    set_cookie = logged_in.headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie
    assert "SameSite=lax" in set_cookie or "samesite=lax" in set_cookie.lower()

    listing = client.get("/quotes")
    assert listing.status_code == 200
    assert "Saved quotes" in listing.text
    assert "Sign out" in listing.text
    assert "API key" not in listing.text
    assert 'type="password"' not in listing.text

    saved = client.post("/v1/quotes", json=_payload("tenant-a"), headers=ORIGIN)
    assert saved.status_code == 201
    quote_id = saved.json()["id"]
    assert client.get("/v1/quotes").json()[0]["id"] == quote_id
    assert client.get(f"/v1/quotes/{quote_id}").status_code == 200

    other = client.get("/v1/quotes", headers={"X-API-Key": keys["tenant-b"]})
    assert other.status_code == 200
    assert other.json() == []

    estimate = client.get("/estimate")
    assert estimate.status_code == 200
    assert 'name="tenant_id" value="tenant-a"' in estimate.text
    assert "Save quote" in estimate.text
    assert "API key" not in estimate.text


def test_signed_in_home_redirects_to_estimate(shop) -> None:
    client, _keys = shop
    anonymous = client.get("/", follow_redirects=False)
    assert anonymous.status_code == 200
    assert "Quote faster. Win more jobs." in anonymous.text
    assert 'href="/signup"' in anonymous.text
    assert 'href="/login"' in anonymous.text
    logged_in = _login(client, next="/estimate")
    assert logged_in.status_code == 303
    home = client.get("/", follow_redirects=False)
    assert home.status_code == 303
    assert home.headers["location"] == "/estimate"
    estimate = client.get("/estimate")
    assert estimate.status_code == 200
    header = estimate.text.split("<header", 1)[1].split("</header>", 1)[0]
    assert 'alt="INCHQUOTE"' in header
    assert "New Estimate" in header
    assert 'href="/estimate"' in header
    assert "Saved Quotes" in header
    assert 'href="/quotes"' in header
    assert 'href="/billing"' in header
    assert 'href="/privacy"' in header
    assert 'action="/logout"' in header
    assert "Create account / Sign up" not in header
    assert 'href="/signup"' not in header


def test_production_estimate_requires_shop_sign_in(shop, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _keys = shop
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.setenv("STONE_ESTIMATOR_SESSION_SECRET", "shop-login-production-secret")
    get_settings.cache_clear()
    denied = client.get("/estimate", follow_redirects=False)
    assert denied.status_code == 303
    assert denied.headers["location"] == "/login?next=/estimate"
    posted = client.post(
        "/estimate",
        data={"piece_length_in": "96", "piece_depth_in": "25.5"},
        headers=ORIGIN,
        follow_redirects=False,
    )
    assert posted.status_code == 303
    assert posted.headers["location"] == "/login?next=/estimate"
    https = TestClient(client.app, base_url="https://testserver")
    logged_in = https.post(
        "/login",
        data={"email": "owner@example.com", "password": PASSWORD, "next": "/estimate"},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert logged_in.status_code == 303
    allowed = https.get("/estimate")
    assert allowed.status_code == 200
    assert "Pieces and size" in allowed.text
    assert 'name="tenant_id" value="tenant-a"' in allowed.text


def test_cookie_write_requires_same_origin(shop) -> None:
    client, _keys = shop
    assert _login(client).status_code == 303
    blocked = client.post("/v1/quotes", json=_payload("tenant-a"))
    assert blocked.status_code == 403
    foreign = client.post(
        "/v1/quotes",
        json=_payload("tenant-a"),
        headers={"Origin": "https://evil.example"},
    )
    assert foreign.status_code == 403
    allowed = client.post("/v1/quotes", json=_payload("tenant-a"), headers=ORIGIN)
    assert allowed.status_code == 201


def test_api_key_clients_skip_csrf_and_still_work(shop) -> None:
    client, keys = shop
    saved = client.post(
        "/v1/quotes",
        json=_payload("tenant-a"),
        headers={"X-API-Key": keys["tenant-a"]},
    )
    assert saved.status_code == 201
    listed = client.get("/v1/quotes", headers={"X-API-Key": keys["tenant-a"]})
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == saved.json()["id"]


def test_login_rejects_cross_site_post_and_open_next(shop) -> None:
    client, _keys = shop
    blocked = _login(client, headers={"Origin": "https://evil.example"})
    assert blocked.status_code == 403
    opaque = _login(client, headers={"Origin": "null"})
    assert opaque.status_code == 403
    via_referer = _login(
        client,
        headers={"Origin": "null", "Referer": "http://testserver/login"},
    )
    assert via_referer.status_code == 303
    redirected = _login(client, next="https://evil.example/phish")
    assert redirected.status_code == 303
    assert redirected.headers["location"] == "/estimate"


def test_login_rate_limit(shop) -> None:
    client, _keys = shop
    last = None
    for _ in range(6):
        last = _login(client, password="wrong-password")
    assert last is not None
    assert last.status_code == 429
    assert last.headers.get("retry-after")


def test_disabled_user_cannot_keep_a_session(shop) -> None:
    client, _keys = shop
    assert _login(client).status_code == 303
    assert client.get("/v1/quotes").status_code == 200
    from stone_estimator.db.session import get_session_factory

    with open_tenant_session(get_session_factory(), "tenant-a") as session:
        disable_shop_user(session, "tenant-a", "owner@example.com")
    assert client.get("/v1/quotes").status_code == 401
    again = _login(client)
    assert again.status_code == 401


def test_logout_clears_the_session(shop) -> None:
    client, _keys = shop
    assert _login(client).status_code == 303
    assert client.get("/quotes").status_code == 200
    logged_out = client.post("/logout", headers=ORIGIN, follow_redirects=False)
    assert logged_out.status_code == 303
    listing = client.get("/quotes", follow_redirects=False)
    assert listing.status_code == 303
    assert listing.headers["location"].startswith("/login?next=")
