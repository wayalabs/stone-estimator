from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stone_estimator.config import Settings, get_settings
from stone_estimator.main import create_app
from tests.conftest import DATA_DIR


@pytest.fixture
def client() -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=DATA_DIR)
    return TestClient(app)


def body(**kw):
    base = {
        "tenant_id": "example",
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
        "quartz_disclosure_acknowledged": True,
    }
    base.update(kw)
    return base


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"


def test_check_returns_priced_estimate(client: TestClient) -> None:
    r = client.post("/v1/estimate/check", json=body(addons={"kitchen_sink_cutout": 1}))
    assert r.status_code == 200
    data = r.json()
    assert data["valid"] is True
    assert data["subtotal_cents"] == 230_000
    assert data["total_cents"] == 230_000
    assert data["terms"] == "fifty_fifty"
    assert [i["amount_cents"] for i in data["deposit_schedule"]] == [115_000, 115_000]
    assert data["tax"]["treatment"] == "construction_contract"
    assert "cpa_note" not in data["tax"]
    assert data["cash_or_zelle_total_cents"] == 230_000
    assert data["card_option"]["fee_cents"] == 5_750


def test_check_rejects_corian_and_solid_surface(client: TestClient) -> None:
    for payload in (
        body(material_name="Corian X", specified_material="Corian"),
        body(material_category="quartz", material_name="Solid Surface White"),
        body(
            material_category="marble",
            material_name="Example",
            specified_material="solid-surface",
            material_override=True,
            rate_cents_per_sq_ft=7000,
        ),
    ):
        response = client.post("/v1/estimate/check", json=payload)
        assert response.status_code == 422
        assert "natural stone and quartz only" in response.json()["detail"].lower()
        assert "corian" in response.json()["detail"].lower()


def test_check_small_job_lump_sum(client: TestClient) -> None:
    data = client.post("/v1/estimate/check", json=body(sq_ft_override=8)).json()
    assert data["terms"] == "lump_sum" and len(data["deposit_schedule"]) == 1


def test_check_pricing_error_reported(client: TestClient) -> None:
    data = client.post("/v1/estimate/check", json=body(material_category="chevron")).json()
    assert data["valid"] is False and "chevron" in data["errors"][0]


def test_check_unknown_tenant_404(client: TestClient) -> None:
    assert client.post("/v1/estimate/check", json=body(tenant_id="nobody")).status_code == 404


def test_check_invalid_body_422(client: TestClient) -> None:
    assert client.post("/v1/estimate/check", json=body(thickness="5cm")).status_code == 422


def test_check_tax_needs_review_out_of_state(client: TestClient) -> None:
    data = client.post("/v1/estimate/check", json=body(project_state="KY")).json()
    assert data["tax"]["treatment"] == "needs_review"
    assert data["tax"]["tax_cents"] == 0


def test_check_includes_three_budget_totals(tmp_path: Path) -> None:
    """When a synthetic supplier catalog is present, check returns three totals."""
    import shutil

    from stone_estimator.stone.catalog import save_supplier_catalog
    from stone_estimator.stone.suppliers import parse_source

    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    fixture = (
        Path(__file__).resolve().parent / "fixtures" / "suppliers" / "example-mont-pricelist.txt"
    )
    catalog = parse_source("mont", fixture)
    save_supplier_catalog(data, "example", "example-mont", catalog)

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=data)
    client = TestClient(app)
    data_out = client.post(
        "/v1/estimate/check",
        json=body(
            material_category="granite",
            material_name="Example",
            thickness="3cm",
            sq_ft_override=40,
            rate_cents_per_sq_ft=5500,
            customer_relationship="repeat",
        ),
    ).json()
    assert data_out["valid"] is True
    assert data_out["stage"] == "preliminary"
    payload = data_out["budget_options"]
    assert payload["is_ballpark"] is True
    assert "subject to change" in payload["disclaimer"].lower()
    assert payload["source_list_dates"]
    tiers = [o["tier"] for o in payload["options"]]
    assert tiers == ["good", "better", "best"]
    totals = [o["total_cents"] for o in payload["options"]]
    assert totals[0] < totals[1] < totals[2]
    for option in payload["options"]:
        assert option["supplier"] == "Mont Surfaces"
        assert option["example_color"]  # exact printed name
        assert option["cash_or_zelle_total_cents"] == option["total_cents"]
        assert "representative_price_cents" not in option
        assert "internal_breakdown" not in option
        assert "price_spread" not in option
        assert "comparable_cents" not in option
        for alt in option["also_available_from"]:
            assert "comparable_cents" not in alt


def test_check_budget_options_empty_without_catalogs(client: TestClient) -> None:
    data = client.post("/v1/estimate/check", json=body()).json()
    assert data["valid"] is True
    assert data["stage"] == "preliminary"
    payload = data["budget_options"]
    assert payload["is_ballpark"] is True
    assert payload["options"] == []


def test_check_preliminary_without_rate_returns_budget_only(tmp_path: Path) -> None:
    import shutil

    from stone_estimator.stone.catalog import save_supplier_catalog
    from stone_estimator.stone.suppliers import parse_source

    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    fixture = (
        Path(__file__).resolve().parent / "fixtures" / "suppliers" / "example-mont-pricelist.txt"
    )
    catalog = parse_source("mont", fixture)
    save_supplier_catalog(data, "example", "example-mont", catalog)

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=data)
    client = TestClient(app)
    payload = body(
        material_category="granite",
        material_name="Example",
        thickness="3cm",
        sq_ft_override=None,
        approx_sq_ft=40,
        rate_cents_per_sq_ft=None,
        customer_relationship="repeat",
    )
    data_out = client.post("/v1/estimate/check", json=payload).json()
    assert data_out["valid"] is True
    assert data_out["stage"] == "preliminary"
    assert data_out["total_cents"] is None
    assert data_out["sq_ft"] == 40
    options = data_out["budget_options"]["options"]
    assert [o["tier"] for o in options] == ["good", "better", "best"]
    assert "preliminary_estimate" in {f["code"] for f in data_out["warnings"]}


def test_check_final_uses_price_book_and_optional_budget(client: TestClient) -> None:
    data = client.post(
        "/v1/estimate/check",
        json=body(stage="final", measured_takeoff=True, customer_relationship="repeat"),
    ).json()
    assert data["valid"] is True
    assert data["stage"] == "final"
    assert data["total_cents"] == 40 * 5500
    # No supplier catalogs in the default fixture data dir.
    assert data["budget_options"] is None
