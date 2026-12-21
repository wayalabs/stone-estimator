"""Selecting Good/Better/Best must update the payload that Save quote posts."""

import json
import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stone_estimator.config import get_settings
from stone_estimator.db import (
    Base,
    create_tenant,
    dispose_engine,
    make_engine,
    make_session_factory,
)
from stone_estimator.db.session import open_tenant_session
from stone_estimator.keys import issue_api_key
from stone_estimator.main import create_app
from stone_estimator.stone.catalog import save_supplier_catalog
from stone_estimator.stone.suppliers import parse_source
from tests.conftest import DATA_DIR
from tests.test_web import _form

_REQUEST = re.compile(
    r'<script type="application/json" id="estimate-request">(.*?)</script>',
    re.S,
)
_GOOD = re.compile(
    r'<button[^>]*class="option option-good"[^>]*>',
    re.S,
)


def _attr(tag: str, name: str) -> str:
    match = re.search(rf'{name}="([^"]*)"', tag)
    assert match, name
    return match.group(1)


@pytest.fixture
def catalog_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    fixture = (
        Path(__file__).resolve().parent / "fixtures" / "suppliers" / "example-mont-pricelist.txt"
    )
    save_supplier_catalog(data, "example", "example-mont", parse_source("mont", fixture))
    url = f"sqlite:///{tmp_path / 'quotes.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data))
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with open_tenant_session(factory, "example") as session:
        create_tenant(session, "example", "Example")
        _row, raw = issue_api_key(session, "example", "test")
    engine.dispose()
    app = create_app()
    with TestClient(app) as client:
        yield client, raw
    dispose_engine()
    get_settings.cache_clear()


def test_tier_choice_rewrites_the_save_payload(catalog_client) -> None:
    client, _key = catalog_client
    page = client.post(
        "/estimate",
        data=_form(
            material_category="granite",
            material_name="Example",
            installed_price="55.00",
        ),
        headers={"Origin": "http://testserver"},
    )
    assert page.status_code == 200
    html = page.text
    request_match = _REQUEST.search(html)
    good_match = _GOOD.search(html)
    assert request_match and good_match
    payload = json.loads(request_match.group(1))
    good = good_match.group(0)
    tier_rate = int(_attr(good, "data-rate-cents"))
    assert payload["rate_cents_per_sq_ft"] == 5500
    assert tier_rate != payload["rate_cents_per_sq_ft"]
    script = client.get("/static/estimate.js").text
    assert "writePayload" in script
    assert "rate_cents_per_sq_ft" in script
    assert "applyFormToPayload" in script


def test_saving_the_selected_tier_rate_matches_that_option(catalog_client) -> None:
    client, key = catalog_client
    page = client.post(
        "/estimate",
        data=_form(
            material_category="granite",
            material_name="Example",
            installed_price="55.00",
        ),
        headers={"Origin": "http://testserver"},
    )
    html = page.text
    payload = json.loads(_REQUEST.search(html).group(1))
    good = _GOOD.search(html).group(0)
    stale = client.post("/v1/quotes", headers={"X-API-Key": key}, json=payload)
    assert stale.status_code == 201
    stale_total = stale.json()["total_cents"]

    updated = dict(payload)
    updated["rate_cents_per_sq_ft"] = int(_attr(good, "data-rate-cents"))
    color = _attr(good, "data-color")
    if color:
        updated["material_name"] = color
    saved = client.post("/v1/quotes", headers={"X-API-Key": key}, json=updated)
    assert saved.status_code == 201
    body = saved.json()
    assert body["quote"]["request"]["rate_cents_per_sq_ft"] == updated["rate_cents_per_sq_ft"]
    assert body["total_cents"] == int(_attr(good, "data-total-cents"))
    assert body["total_cents"] != stale_total
