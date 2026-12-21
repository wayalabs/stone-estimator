"""Corian removal, MSI cleanup, Marble pricing, and the quartz disclosure."""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from pypdf import PdfReader

from stone_estimator.config import Settings, get_settings
from stone_estimator.main import create_app
from stone_estimator.pipeline.disclosure import QUARTZ_DISCLOSURE_NOTE
from stone_estimator.pipeline.models import Quote
from stone_estimator.pipeline.pricebook import PriceBook
from stone_estimator.pipeline.pricing import price_quote
from stone_estimator.pipeline.render import load_brand_profile, render_quote_pdf
from stone_estimator.pipeline.tax import TaxTable
from tests.conftest import DATA_DIR, REPO_ROOT, make_request
from tests.test_api_quotes import World, _auth, _payload, world  # noqa: F401
from tests.test_web import ORIGIN, _form

_MSI = re.compile(r"\bmsi\b", re.IGNORECASE)
_SKIP_SCAN = {".git", ".venv", "__pycache__", ".ruff_cache", ".pytest_cache"}


def _client() -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=DATA_DIR)
    return TestClient(app)


def _pdf_text(pdf: bytes) -> str:
    return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages)


def test_estimate_page_has_no_corian_or_solid_surface() -> None:
    page = _client().get("/estimate").text
    lowered = page.lower()
    assert "corian" not in lowered
    assert "solid surface" not in lowered
    assert "solid-surface" not in lowered
    assert 'id="quartz-disclosure-modal"' in page
    assert "Switch to Natural Stone" in page
    assert "I understand and acknowledge this Quartz disclosure" in page
    assert "Continue with Quartz" in page
    assert "crystalline silica" in lowered
    assert "high heat" in lowered


def test_form_rejects_corian_and_requires_quartz_acknowledgment() -> None:
    client = _client()
    blocked = client.post(
        "/estimate",
        data=_form(material_name="Corian Glacier"),
        headers=ORIGIN,
    )
    assert blocked.status_code == 422
    assert "natural stone and quartz only" in blocked.text.lower()

    missing = client.post(
        "/estimate",
        data=_form(quartz_disclosure_acknowledged=None),
        headers=ORIGIN,
    )
    assert missing.status_code == 422
    assert "quartz silica, heat, and chemical disclosure" in missing.text.lower()

    accepted = client.post("/estimate", data=_form(), headers=ORIGIN)
    assert accepted.status_code == 200
    assert "Quartz Disclosure" in accepted.text
    assert "crystalline silica" in accepted.text.lower()


def test_api_blocks_quartz_without_acknowledgment_and_allows_natural_stone() -> None:
    client = _client()
    blocked = client.post(
        "/v1/estimate/check",
        json={
            "tenant_id": "example",
            "customer": {"name": "Test Customer"},
            "project_name": "Test project",
            "project_address": "1 Example St",
            "project_state": "OH",
            "material_category": "quartz",
            "material_name": "Example White",
            "thickness": "3cm",
            "sq_ft_override": 40,
            "rate_cents_per_sq_ft": 5500,
        },
    )
    assert blocked.status_code == 422
    assert "disclosure" in blocked.json()["detail"].lower()

    quartz = client.post(
        "/v1/estimate/check",
        json={
            "tenant_id": "example",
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
    assert quartz.status_code == 200
    assert quartz.json()["disclosure"] == QUARTZ_DISCLOSURE_NOTE

    granite = client.post(
        "/v1/estimate/check",
        json={
            "tenant_id": "example",
            "customer": {"name": "Test Customer"},
            "project_name": "Test project",
            "project_address": "1 Example St",
            "project_state": "OH",
            "material_category": "granite",
            "material_name": "Example Gray",
            "thickness": "3cm",
            "sq_ft_override": 40,
            "rate_cents_per_sq_ft": 4500,
        },
    )
    assert granite.status_code == 200
    assert granite.json()["disclosure"] is None


def test_marble_prices_without_missing_band_warning(
    t001_book: PriceBook, tax_table: TaxTable
) -> None:
    quote = price_quote(
        make_request(
            tenant_id="t001",
            material_category="marble",
            material_name="Carrara",
            rate_cents_per_sq_ft=7200,
        ),
        t001_book,
        tax_table,
    )
    codes = {flag.code for flag in quote.flags}
    assert "price_band_missing" not in codes
    assert quote.total_cents == 40 * 7200

    page = _client().get("/estimate", params={"tenant_id": "t001", "material_category": "marble"})
    assert page.status_code == 200
    assert "Book price for Marble: $72.00–$160.00 per sq ft" in page.text
    assert "No book price is on file for Marble" not in page.text

    priced = _client().post(
        "/estimate",
        data=_form(
            tenant_id="t001",
            material_category="marble",
            material_name="Carrara",
            installed_price="72.00",
            quartz_disclosure_acknowledged=None,
        ),
        headers=ORIGIN,
    )
    assert priced.status_code == 200
    assert "No price band on file for marble" not in priced.text
    assert "price_band_missing" not in priced.text
    assert "$" in priced.text


def test_quartz_pdf_includes_disclosure_and_granite_pdf_does_not(
    example_book: PriceBook, tax_table: TaxTable, data_dir: Path
) -> None:
    brand = load_brand_profile(data_dir, "example")
    quartz = price_quote(make_request(), example_book, tax_table).model_copy(
        update={"approved": True, "quote_number": "1001"}
    )
    granite = price_quote(
        make_request(
            material_category="granite",
            material_name="Example Gray",
            rate_cents_per_sq_ft=4500,
        ),
        example_book,
        tax_table,
    ).model_copy(update={"approved": True, "quote_number": "1002"})
    quartz_text = _pdf_text(render_quote_pdf(quartz, brand))
    granite_text = _pdf_text(render_quote_pdf(granite, brand))
    assert "Quartz Disclosure" in quartz_text
    assert "crystalline silica" in quartz_text.lower()
    assert "Quartz Disclosure" not in granite_text


def test_historical_quote_snapshot_without_disclosure_flag_still_reads() -> None:
    payload = make_request().model_dump(mode="json")
    payload.pop("quartz_disclosure_acknowledged")
    quote = Quote.model_validate(
        {
            "tenant_id": "example",
            "request": payload,
            "line_items": [],
            "subtotal_cents": 0,
            "total_cents": 0,
        }
    )
    assert quote.request.quartz_disclosure_acknowledged is False
    assert quote.request.material_category.value == "quartz"


def test_saved_quartz_quote_pdf_includes_disclosure(world: World) -> None:  # noqa: F811
    saved = world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-a"]),
        json=_payload("tenant-a"),
    )
    assert saved.status_code == 201
    quote_id = saved.json()["id"]
    pdf = world.client.get(
        f"/v1/quotes/{quote_id}/pdf",
        headers=_auth(world.keys["tenant-a"]),
        params={"draft": True},
    )
    assert pdf.status_code == 200
    assert "Quartz Disclosure" in _pdf_text(pdf.content)

    blocked = world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-a"]),
        json=_payload("tenant-a", quartz_disclosure_acknowledged=False),
    )
    assert blocked.status_code == 422


def test_no_msi_references_remain() -> None:
    hits: list[str] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_SCAN for part in path.parts):
            continue
        if path.name == "test_cleanup_disclosure.py":
            continue
        if path.suffix.lower() not in {
            ".py",
            ".html",
            ".js",
            ".css",
            ".yaml",
            ".yml",
            ".md",
            ".txt",
            ".json",
            ".ini",
        }:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if _MSI.search(text):
            hits.append(str(path.relative_to(REPO_ROOT)))
    assert hits == []
