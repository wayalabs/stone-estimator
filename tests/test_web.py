"""Server-rendered pages: home, estimator, check results, and no cost leaks."""

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stone_estimator.config import Settings, get_settings
from stone_estimator.db.session import dispose_engine
from stone_estimator.main import create_app
from tests.conftest import DATA_DIR

ORIGIN = {"Origin": "http://testserver"}

LEAKS = (
    "internal_breakdown",
    "representative_price",
    "comparable_cents",
    "price_spread",
    "slab_unit_cost",
    "slab_markup",
    "min_profit",
    "cost_plus",
    "supplier_tax",
    "Slab cost",
    "Fabricator and installer",
    "representative cost",
    "basis point",
)


@pytest.fixture
def client() -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=DATA_DIR)
    return TestClient(app)


def _assert_no_leaks(text: str) -> None:
    for marker in LEAKS:
        assert marker not in text, marker


def _form(**overrides: object) -> dict[str, str]:
    body = {
        "tenant_id": "example",
        "piece_length_in": "96",
        "piece_depth_in": "60",
        "backsplash_height_in": "0",
        "area": "Kitchen",
        "material_category": "quartz",
        "material_name": "Example White",
        "thickness": "3cm",
        "customer_type": "homeowner",
        "customer_relationship": "repeat",
        "customer_name": "Alex Rivera",
        "project_name": "Kitchen",
        "project_address": "100 Main St",
        "project_state": "OH",
        "installed_price": "55.00",
        "quartz_disclosure_acknowledged": "true",
    }
    for key, value in overrides.items():
        if value is None:
            body.pop(key, None)
        else:
            body[key] = str(value)
    return body


def test_documented_default_tenant_opens_that_book(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STONE_ESTIMATOR_DEFAULT_TENANT", "t001")
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(DATA_DIR))
    get_settings.cache_clear()
    try:
        page = TestClient(create_app()).get("/estimate").text
    finally:
        get_settings.cache_clear()
    assert 'name="tenant_id" value="t001"' in page
    assert "Company price book" not in page
    assert "Book price for Quartz: $60.00–$78.00 per sq ft" in page
    assert 'value="60.00"' in page
    _assert_no_leaks(page)


def test_home_renders(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    page = response.text
    assert "Quote faster. Win more jobs." in page
    assert "Countertop &amp; stone estimating built for shops." in page
    assert "Price any kitchen in 60 seconds." in page
    assert "Add countertops, islands, cutouts, and edges right from your phone." in page
    assert "Good, Better, Best PDF quotes." in page
    assert "Send clean, shop-branded estimates customers can approve on the spot." in page
    assert "Private rates. Built-in safety." in page
    assert "Your price book stays locked to your shop" in page
    assert "natural stone focus and Quartz disclosure built in." in page
    assert "$29/mo Shop Pro" in page
    assert "$4.99 Single-Quote Pass" in page
    assert "126″" in page
    assert "42 sq ft" in page
    assert page.count("data-deck-slide") == 4
    assert page.count("data-deck-dot") == 4
    assert "data-deck-track" in page
    assert "data-deck-skip" in page
    assert 'class="welcome"' in page
    assert "Inchquote" in page
    assert "<title>Inchquote</title>" in page
    assert 'href="/signup"' in page
    assert ">Create account</a>" in page
    assert 'class="button button-primary" href="/signup"' in page
    assert 'href="/login"' in page
    assert ">Log in</a>" in page
    assert 'class="button welcome-login" href="/login"' in page
    assert 'href="/privacy"' in page
    assert "Create account / Sign up" in page
    assert 'alt="INCHQUOTE"' in page
    assert "inchquote-lockup-light.svg" in page
    assert "data-nav-toggle" in page
    assert 'aria-expanded="false"' in page
    assert 'href="/quotes"' not in page
    assert "Start free shop setup" not in page
    assert "Sign in to your shop" not in page
    assert "Create shop account" not in page
    assert "Pick your plan" not in page
    assert "Send your first quote" not in page
    assert "PDF" in page
    assert "og-card.png" in page
    assert "apple-touch-icon.png" in page
    assert "onboard.js" in page
    assert "<script>" not in page
    assert "onclick=" not in page
    assert "onload=" not in page
    assert "javascript:" not in page
    lowered = page.lower()
    for external in ("fonts.googleapis", "cdn.jsdelivr", "unpkg.com", "cdnjs.cloudflare"):
        assert external not in lowered
    csp = response.headers["content-security-policy"]
    script_src = csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "'self'" in script_src
    assert "unsafe-inline" not in script_src
    assert "focused-shell" in page
    assert 'href="/estimate"' not in page
    assert "Book price" not in page
    assert "$50.00" not in page
    assert "$60.00" not in page
    assert "This screen does not" not in page
    assert "Nothing on this site is a shop logo" not in page
    assert "Example Countertops" not in page
    assert "Not Found" not in page
    _assert_no_leaks(page)


def _header(html: str) -> str:
    return html.split("<header", 1)[1].split("</header>", 1)[0]


def test_signed_out_header_hides_estimate_and_quotes(client: TestClient) -> None:
    for path in ("/", "/login", "/signup", "/privacy"):
        page = client.get(path)
        assert page.status_code == 200
        header = _header(page.text)
        assert 'alt="INCHQUOTE"' in header
        assert "inchquote-lockup-light.svg" in header
        assert "data-nav-toggle" in header
        assert 'aria-controls="site-menu"' in header
        assert "Create account / Sign up" in header
        assert 'href="/signup"' in header
        assert 'href="/login"' in header
        assert 'href="/privacy"' in header
        assert 'href="/estimate"' not in header
        assert 'href="/quotes"' not in header
        assert "New Estimate" not in header
        assert "Saved Quotes" not in header
        _assert_no_leaks(page.text)


def test_signed_out_home_does_not_leak_tenant_prices(client: TestClient) -> None:
    page = client.get("/").text
    assert "Book price for Quartz" not in page
    assert "installed_price" not in page
    assert "internal_breakdown" not in page
    _assert_no_leaks(page)


def test_estimator_page_renders(client: TestClient) -> None:
    response = client.get("/estimate")
    assert response.status_code == 200
    page = response.text
    assert "Pieces and size" in page
    assert 'name="piece_length_in"' in page
    assert 'name="piece_depth_in"' in page
    assert 'name="backsplash_height_in"' in page
    assert 'name="approx_sq_ft"' not in page
    assert 'name="approx_linear_ft"' not in page
    assert "Quartz" in page and "Granite" in page
    assert "Quartzite" in page and "Marble" in page
    assert "Homeowner" in page and "Repeat" in page
    assert "Book price for Quartz: $50.00–$60.00 per sq ft" in page
    assert 'value="50.00"' in page
    assert "Kitchen sink cutout" in page
    assert "$100.00" in page
    assert "data-save-piece" in page
    assert "data-edit-piece" in page
    assert "data-piece-summary" in page
    assert 'type="password"' not in page
    assert "API key" not in page
    assert "Sign in" in page
    assert "sessionStorage" not in page
    assert "Company price book" not in page
    assert 'id="tenant_id"' not in page
    assert 'name="tenant_id"' in page
    assert 'id="area"' not in page
    assert "Flooring" not in page
    assert "General remodel" not in page
    assert "House modification" not in page
    assert 'data-step="1"' in page and 'data-step="4"' in page
    _assert_no_leaks(page)


def test_check_flow_renders_customer_prices(client: TestClient) -> None:
    response = client.post(
        "/estimate", data=_form(**{"addon_kitchen_sink_cutout": "1"}), headers=ORIGIN
    )
    assert response.status_code == 200
    page = response.text
    assert "subject to change" in page.lower()
    assert "Deposit" in page
    assert "$2,300.00" in page
    assert "$1,150.00" in page
    assert "Card fee" in page or "card payment" in page.lower()
    assert "Kitchen sink cutout" in page
    assert "Alex Rivera" in page
    assert "slab_unit_cost" not in page
    assert "Good, better, and best options appear when supplier lists are on file" in page
    assert 'class="option ' not in page
    assert "Your estimate" in page
    assert "Firm total" in page
    _assert_no_leaks(page)


def test_inches_round_up_and_needs_review(client: TestClient) -> None:
    response = client.post(
        "/estimate",
        data=_form(
            piece_length_in="120",
            piece_depth_in="25.5",
            project_state="KY",
        ),
        headers=ORIGIN,
    )
    assert response.status_code == 200
    page = response.text
    assert "21.25" in page
    assert page.count("21 sq ft") >= 1
    assert "needs review" in page.lower()
    _assert_no_leaks(page)


def test_t001_book_price_loads(client: TestClient) -> None:
    response = client.get("/estimate", params={"tenant_id": "t001"})
    assert response.status_code == 200
    page = response.text
    assert "Book price for Quartz: $60.00–$78.00 per sq ft" in page
    assert 'value="60.00"' in page
    assert 'name="tenant_id" value="t001"' in page
    assert "Kitchen sink cutout" in page
    assert "$200.00" in page
    _assert_no_leaks(page)
    marble = client.get("/estimate", params={"tenant_id": "t001", "material_category": "marble"})
    assert marble.status_code == 200
    assert "Book price for Marble: $72.00–$160.00 per sq ft" in marble.text
    assert "No book price is on file for Marble" not in marble.text
    assert 'name="installed_price"' in marble.text
    assert 'value="72.00"' in marble.text
    _assert_no_leaks(marble.text)


def test_missing_size_is_a_form_error(client: TestClient) -> None:
    response = client.post(
        "/estimate",
        data=_form(piece_length_in=None, piece_depth_in=None),
        headers=ORIGIN,
    )
    assert response.status_code == 422
    assert "inches" in response.text.lower()
    assert "text/html" in response.headers["content-type"]


def test_catalog_budget_options_hide_supplier_costs(tmp_path: Path) -> None:
    from stone_estimator.stone.catalog import save_supplier_catalog
    from stone_estimator.stone.suppliers import parse_source

    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    fixture = (
        Path(__file__).resolve().parent / "fixtures" / "suppliers" / "example-mont-pricelist.txt"
    )
    save_supplier_catalog(data, "example", "example-mont", parse_source("mont", fixture))

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=data)
    client = TestClient(app)
    response = client.post(
        "/estimate",
        data=_form(
            material_category="granite",
            material_name="Example",
            installed_price=None,
            customer_relationship="repeat",
        ),
        headers=ORIGIN,
    )
    assert response.status_code == 200
    page = response.text
    assert "Good" in page and "Better" in page and "Best" in page
    assert 'class="option option-good"' in page
    assert 'type="button"' in page
    assert "data-rate=" in page
    assert "Mont Surfaces" not in page
    assert "subject to change" in page.lower()
    assert "Deposit" in page
    assert "Cash or Zelle" in page
    _assert_no_leaks(page)
    assert "example-mont" not in page
    assert "effective_date" not in page


def test_static_assets_and_script_hide_costs(client: TestClient) -> None:
    from importlib.resources import files

    root = files("stone_estimator.web")
    assert root.joinpath("templates/home.html").is_file()
    assert root.joinpath("templates/estimate.html").is_file()
    assert root.joinpath("templates/quotes.html").is_file()
    assert root.joinpath("templates/quote.html").is_file()
    assert root.joinpath("templates/login.html").is_file()
    assert root.joinpath("templates/signup.html").is_file()
    assert root.joinpath("templates/billing.html").is_file()
    assert root.joinpath("templates/onboard_steps.html").is_file()
    assert root.joinpath("static/app.css").is_file()
    assert root.joinpath("static/estimate.js").is_file()
    assert root.joinpath("static/quotes.js").is_file()
    assert root.joinpath("static/nav.js").is_file()
    assert root.joinpath("static/onboard.js").is_file()
    assert root.joinpath("static/brand/png/og-card.png").is_file()
    assert root.joinpath("static/fonts/BarlowCondensed-ExtraBold.woff2").is_file()

    css = client.get("/static/app.css")
    tokens = client.get("/static/brand/tokens/brand-tokens.css")
    lockup = client.get("/static/brand/svg/inchquote-lockup-light.svg")
    og_card = client.get("/static/brand/png/og-card.png")
    font = client.get("/static/fonts/Inter-Regular.woff2")
    script = client.get("/static/estimate.js")
    quotes_script = client.get("/static/quotes.js")
    nav_script = client.get("/static/nav.js")
    onboard_script = client.get("/static/onboard.js")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert tokens.status_code == 200
    assert lockup.status_code == 200
    assert og_card.status_code == 200
    assert font.status_code == 200
    assert "--iq-copper: #C2622D" in tokens.text
    assert "--iq-copper-deep: #A04E22" in tokens.text
    assert "Barlow Condensed" in css.text
    assert "tabular-nums" in css.text
    assert "scroll-snap-type: x mandatory" in css.text
    assert "prefers-reduced-motion" in css.text
    assert script.status_code == 200
    assert quotes_script.status_code == 200
    assert nav_script.status_code == 200
    assert onboard_script.status_code == 200
    assert "javascript" in onboard_script.headers["content-type"]
    assert "ArrowRight" in onboard_script.text
    assert "ArrowLeft" in onboard_script.text
    assert "prefers-reduced-motion" in onboard_script.text
    assert "scrollTo" in onboard_script.text
    assert "onclick" not in onboard_script.text
    assert "console.log" not in onboard_script.text
    _assert_no_leaks(onboard_script.text)
    assert "aria-expanded" in nav_script.text
    assert "Escape" in nav_script.text
    text = script.text
    assert "sessionStorage" not in text
    assert "X-API-Key" not in text
    assert "credentials" in text
    assert "/login?next=" in text
    assert "rate_cents_per_sq_ft" in text
    assert "writePayload" in text
    assert "sessionStorage" not in quotes_script.text
    assert "X-API-Key" not in quotes_script.text
    assert "credentials" in quotes_script.text
    _assert_no_leaks(quotes_script.text)
    missing_band = text.split("No book price is on file", 1)[1]
    assert 'priceInput.value = ""' in missing_band.split("return;", 1)[0]
    assert "console.log" not in text
    _assert_no_leaks(text)
    _assert_no_leaks(css.text)


def test_quotes_pages_redirect_to_login_when_signed_out(client: TestClient) -> None:
    listing = client.get("/quotes", follow_redirects=False)
    assert listing.status_code == 303
    assert listing.headers["location"].startswith("/login?next=")
    assert "quotes" in listing.headers["location"]
    detail = client.get("/quotes/12", follow_redirects=False)
    assert detail.status_code == 303
    assert "/login?next=" in detail.headers["location"]
    login = client.get("/login")
    assert login.status_code == 200
    assert "Sign in" in login.text
    assert 'type="password"' in login.text
    assert 'type="email"' in login.text
    _assert_no_leaks(login.text)


def test_quote_without_database_is_friendly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'empty.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(DATA_DIR))
    get_settings.cache_clear()
    dispose_engine()
    token = "sek.example." + ("a" * 32)
    body = {
        "tenant_id": "example",
        "customer": {"name": "Alex Rivera"},
        "project_name": "Kitchen",
        "project_address": "100 Main St",
        "material_category": "quartz",
        "material_name": "Example White",
        "thickness": "3cm",
        "approx_sq_ft": 40,
        "rate_cents_per_sq_ft": 5500,
        "customer_type": "homeowner",
        "customer_relationship": "repeat",
        "quartz_disclosure_acknowledged": True,
    }
    try:
        client = TestClient(create_app())
        missing = client.post("/v1/quotes", json=body)
        assert missing.status_code == 401
        response = client.post("/v1/quotes", headers={"X-API-Key": token}, json=body)
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert "database isn't available" in detail
        assert token not in response.text
        assert "empty.db" not in response.text
        assert "traceback" not in response.text.lower()
        assert "api_keys" not in response.text.lower()
    finally:
        dispose_engine()
        get_settings.cache_clear()
