"""Supplier catalog import uses synthetic YAML only. Costs stay off the page."""

import shutil
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from stone_estimator.config import get_settings
from stone_estimator.db.models import Base
from stone_estimator.db.session import (
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.main import create_app
from stone_estimator.stone.catalog import save_supplier_catalog
from stone_estimator.stone.catalog_store import (
    import_supplier_catalogs,
    invalidate_catalog_cache,
    load_estimate_catalogs,
)
from stone_estimator.stone.import_db_catalogs import main
from stone_estimator.stone.suppliers import parse_source
from tests.conftest import DATA_DIR

_FAKE_CENTS = 4321


def _fake_catalog() -> dict:
    return {
        "supplier": "Example Quarry",
        "effective_date": "2026-01-15",
        "source_file": "synthetic.txt",
        "list_name": "Synthetic list",
        "active": True,
        "items": [
            {
                "category": "quartz",
                "color_name": "Database Only Stone",
                "thickness": "3cm",
                "price_cents": _FAKE_CENTS,
                "unit": "per_sq_ft",
                "unit_confidence": "printed",
                "page_number": 2,
            }
        ],
    }


def _write_catalog(data_dir: Path, tenant_id: str, catalog_id: str, payload: dict) -> None:
    folder = data_dir / "tenants" / tenant_id / "suppliers"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{catalog_id}.yaml").write_text(
        yaml.safe_dump(payload, sort_keys=False),
        encoding="utf-8",
    )


def _database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path / 'catalogs.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return url


def test_import_round_trip_and_tenant_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _database(tmp_path, monkeypatch)
    private = tmp_path / "private"
    _write_catalog(private, "example", "synthetic-quartz", _fake_catalog())
    other = _fake_catalog()
    other["items"][0]["color_name"] = "Other Tenant Stone"
    _write_catalog(private, "other-tenant", "synthetic-quartz", other)

    engine = make_engine(get_settings().database_url)
    factory = make_session_factory(engine)
    try:
        with open_tenant_session(factory, "example") as session:
            result = import_supplier_catalogs(private, "example", session)
        assert result.catalog_count == 1
        assert result.item_count == 1
        assert result.skipped == 0
        with open_tenant_session(factory, "other-tenant") as session:
            import_supplier_catalogs(private, "other-tenant", session)
    finally:
        engine.dispose()

    loaded = load_estimate_catalogs(tmp_path / "empty", "example")
    assert [item.color_name for catalog in loaded for item in catalog.items] == [
        "Database Only Stone"
    ]
    other_loaded = load_estimate_catalogs(tmp_path / "empty", "other-tenant")
    assert [item.color_name for catalog in other_loaded for item in catalog.items] == [
        "Other Tenant Stone"
    ]
    dispose_engine()
    get_settings.cache_clear()


def test_files_are_used_when_the_database_has_no_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _database(tmp_path, monkeypatch)
    data = tmp_path / "data"
    decoy = _fake_catalog()
    decoy["supplier"] = "Disk Quarry"
    decoy["items"][0]["color_name"] = "Disk Only Stone"
    _write_catalog(data, "example", "decoy", decoy)
    loaded = load_estimate_catalogs(data, "example")
    assert [catalog.supplier for catalog in loaded] == ["Disk Quarry"]
    dispose_engine()
    get_settings.cache_clear()


def test_cli_prints_counts_not_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _database(tmp_path, monkeypatch)
    private = tmp_path / "private"
    _write_catalog(private, "example", "synthetic-quartz", _fake_catalog())
    code = main(["--tenant", "example", "--data-dir", str(private)])
    captured = capsys.readouterr()
    assert code == 0
    assert "imported 1 catalogs for example (1 items, 0 skipped, 0 removed)" in captured.out
    assert str(_FAKE_CENTS) not in captured.out
    assert "Database Only Stone" not in captured.out
    assert "sqlite" not in captured.out.lower()
    dispose_engine()
    get_settings.cache_clear()


def test_estimate_uses_database_catalogs_and_hides_costs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = _database(tmp_path, monkeypatch)
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    decoy = _fake_catalog()
    decoy["supplier"] = "Disk Quarry"
    decoy["items"][0]["color_name"] = "Disk Only Stone"
    decoy["items"][0]["category"] = "granite"
    _write_catalog(data, "example", "decoy", decoy)

    private = tmp_path / "private"
    fixture = (
        Path(__file__).resolve().parent / "fixtures" / "suppliers" / "example-mont-pricelist.txt"
    )
    save_supplier_catalog(private, "example", "example-mont", parse_source("mont", fixture))

    engine = make_engine(url)
    factory = make_session_factory(engine)
    try:
        with open_tenant_session(factory, "example") as session:
            imported = import_supplier_catalogs(private, "example", session)
        assert imported.catalog_count == 1
    finally:
        engine.dispose()
    dispose_engine()

    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data))
    get_settings.cache_clear()
    client = TestClient(create_app())
    response = client.post(
        "/estimate",
        data={
            "tenant_id": "example",
            "piece_length_in": "96",
            "piece_depth_in": "60",
            "backsplash_height_in": "0",
            "material_category": "granite",
            "material_name": "Example",
            "thickness": "3cm",
            "customer_type": "homeowner",
            "customer_relationship": "repeat",
        },
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200
    page = response.text
    assert "Mont Surfaces" not in page
    assert "Good" in page and "Better" in page and "Best" in page
    assert "Disk Only Stone" not in page
    assert "price_cents" not in page
    assert "comparable_cents" not in page
    assert str(_FAKE_CENTS) not in page
    assert "cost_plus" not in page
    assert "slab_markup" not in page
    assert 'type="button"' in page
    assert 'class="option option-good"' in page
    dispose_engine()
    get_settings.cache_clear()


def test_import_deletes_catalogs_removed_from_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _database(tmp_path, monkeypatch)
    private = tmp_path / "private"
    first = _fake_catalog()
    second = _fake_catalog()
    second["items"][0]["color_name"] = "Second Stone"
    _write_catalog(private, "example", "first-list", first)
    _write_catalog(private, "example", "second-list", second)
    engine = make_engine(get_settings().database_url)
    factory = make_session_factory(engine)
    try:
        with open_tenant_session(factory, "example") as session:
            imported = import_supplier_catalogs(private, "example", session)
        assert imported.catalog_count == 2
        (private / "tenants" / "example" / "suppliers" / "second-list.yaml").unlink()
        with open_tenant_session(factory, "example") as session:
            again = import_supplier_catalogs(private, "example", session)
        assert again.catalog_count == 1
        assert again.removed == 1
    finally:
        engine.dispose()
    loaded = load_estimate_catalogs(tmp_path / "empty", "example")
    names = [item.color_name for catalog in loaded for item in catalog.items]
    assert names == ["Database Only Stone"]
    dispose_engine()
    get_settings.cache_clear()
    invalidate_catalog_cache()


def test_catalog_database_reads_are_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _database(tmp_path, monkeypatch)
    private = tmp_path / "private"
    _write_catalog(private, "example", "synthetic-quartz", _fake_catalog())
    engine = make_engine(get_settings().database_url)
    factory = make_session_factory(engine)
    try:
        with open_tenant_session(factory, "example") as session:
            import_supplier_catalogs(private, "example", session)
    finally:
        engine.dispose()
    calls = {"n": 0}
    from stone_estimator.stone import catalog_store

    real = catalog_store._catalogs_from_database

    def counted(tenant_id: str):
        calls["n"] += 1
        return real(tenant_id)

    monkeypatch.setattr(catalog_store, "_catalogs_from_database", counted)
    first = load_estimate_catalogs(tmp_path / "empty", "example")
    second = load_estimate_catalogs(tmp_path / "empty", "example")
    assert calls["n"] == 1
    assert first and second
    assert first[0].items[0].color_name == "Database Only Stone"
    invalidate_catalog_cache("example")
    load_estimate_catalogs(tmp_path / "empty", "example")
    assert calls["n"] == 2
    dispose_engine()
    get_settings.cache_clear()
    invalidate_catalog_cache()


def test_forbidden_shop_name_never_reaches_the_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stone_estimator.stone.suppliers.citiquartz import parse_text

    forbidden = "C" + "&" + "E"
    parsed = parse_text(
        f"{forbidden} Granite\nITEM NAME SQ.FT PRICE\nCT 1 Example White 10 500\n",
        f"{forbidden}-granite.pdf",
    )
    blob = parsed.model_dump_json()
    assert forbidden not in blob
    assert parsed.supplier == "CitiQuartz"
    assert parsed.source_file == "CitiQuartz-granite.pdf"

    _database(tmp_path, monkeypatch)
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    leaked = _fake_catalog()
    forbidden = "C" + "&" + "E"
    leaked["supplier"] = f"{forbidden} Granite"
    leaked["list_name"] = f"{forbidden} Granite November"
    leaked["source_file"] = f"{forbidden}-granite.pdf"
    leaked["items"][0]["category"] = "quartz"
    leaked["items"][0]["color_name"] = f"{forbidden} White"
    _write_catalog(data, "example", "leaked", leaked)
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data))
    get_settings.cache_clear()
    invalidate_catalog_cache()
    client = TestClient(create_app())
    body = {
        "tenant_id": "example",
        "piece_length_in": "96",
        "piece_depth_in": "60",
        "backsplash_height_in": "0",
        "material_category": "quartz",
        "material_name": "Example",
        "thickness": "3cm",
        "customer_type": "homeowner",
        "customer_relationship": "repeat",
        "quartz_disclosure_acknowledged": "true",
    }
    page = client.post("/estimate", data=body, headers={"Origin": "http://testserver"})
    checked = client.post(
        "/v1/estimate/check",
        json={
            "tenant_id": "example",
            "customer": {"name": "Alex Rivera"},
            "project_name": "Kitchen",
            "project_address": "100 Main St",
            "material_category": "quartz",
            "material_name": "Example",
            "thickness": "3cm",
            "pieces": [{"area": "Kitchen", "label": "Run", "length_in": 96, "depth_in": 60}],
            "customer_type": "homeowner",
            "customer_relationship": "repeat",
            "quartz_disclosure_acknowledged": True,
        },
    )
    assert page.status_code == 200
    assert checked.status_code == 200
    for text in (page.text, checked.text):
        assert forbidden not in text
        assert forbidden.replace("&", "&amp;") not in text
    assert "CitiQuartz" in page.text
    dispose_engine()
    get_settings.cache_clear()
    invalidate_catalog_cache()
