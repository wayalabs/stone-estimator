"""Tenant config in the database: import, load, isolation, and no fallback in production."""

import logging
import shutil
from io import BytesIO
from pathlib import Path

import pytest
import reportlab
import yaml
from fastapi.testclient import TestClient
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from sqlalchemy import select

from stone_estimator.config import Settings, get_settings
from stone_estimator.db.models import Base, TenantBrandFileRow, TenantPricebookRow
from stone_estimator.db.session import (
    dispose_engine,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.import_tenant_config import main as import_main
from stone_estimator.keys import issue_api_key
from stone_estimator.main import create_app
from stone_estimator.pipeline.pricebook import PricingConfigError, load_pricebook
from stone_estimator.pipeline.render import RenderError, _register_font_file
from stone_estimator.stone.catalog import save_supplier_catalog
from stone_estimator.stone.catalog_store import import_supplier_catalogs, invalidate_catalog_cache
from stone_estimator.stone.suppliers import parse_source
from stone_estimator.tenant_config import load_tenant_pricebook, tenant_brand
from tests.conftest import DATA_DIR

FONT_DIR = Path(reportlab.__file__).parent / "fonts"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "suppliers"
TENANT = "tenant-a"
OTHER = "tenant-b"


def make_kit(root: Path, tenant: str = TENANT) -> Path:
    """A private data folder with synthetic config. Returns the data folder."""
    folder = root / "tenants" / tenant
    (folder / "brand").mkdir(parents=True)
    book = (DATA_DIR / "tenants" / "example" / "pricebook.yaml").read_text(encoding="utf-8")
    (folder / "pricebook.yaml").write_text(
        book.replace("tenant_id: example", f"tenant_id: {tenant}", 1), encoding="utf-8"
    )
    brand = yaml.safe_load((DATA_DIR / "tenants" / "example" / "branding.yaml").read_text())
    brand.update(
        heading_font=None,
        body_font=None,
        heading_font_file="Vera.ttf",
        body_font_file="Vera.ttf",
        body_bold_font_file="VeraBd.ttf",
        logo_path="logo.png",
    )
    (folder / "branding.yaml").write_text(yaml.safe_dump(brand), encoding="utf-8")
    (folder / "branding.yaml.bak").write_text("backup", encoding="utf-8")
    shutil.copy(FONT_DIR / "Vera.ttf", folder / "brand" / "Vera.ttf")
    shutil.copy(FONT_DIR / "VeraBd.ttf", folder / "brand" / "VeraBd.ttf")
    from PIL import Image

    Image.new("RGB", (16, 16), "#336699").save(folder / "brand" / "logo.png")
    (folder / "brand" / "mark.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (folder / "brand" / "notes.txt").write_text("not a brand asset")
    return root


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path / 'config.db'}"
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", url)
    monkeypatch.delenv("VERCEL", raising=False)
    get_settings.cache_clear()
    dispose_engine()
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    yield url
    dispose_engine()
    get_settings.cache_clear()


def run_import(root: Path, *extra: str, tenant: str = TENANT) -> int:
    return import_main(["--tenant", tenant, "--data-dir", str(root), *extra])


def test_dry_run_validates_without_a_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", "sqlite:////nonexistent/dir/x.db")
    get_settings.cache_clear()
    root = make_kit(tmp_path / "private")
    assert run_import(root, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "dry run: nothing was written" in out
    assert "cost-plus settings present: yes" in out
    assert "confirmed_by_owner: false" in out
    assert "skipped: brand/notes.txt (unsupported type)" in out
    assert "branding.yaml.bak" not in out
    get_settings.cache_clear()


def test_import_stores_config_and_prints_no_prices(
    tmp_path: Path, db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_kit(tmp_path / "private")
    assert run_import(root) == 0
    out = capsys.readouterr().out
    assert "price book: created" in out
    assert "brand kit: 5 created" in out
    assert "slab_markup" not in out
    assert db not in out
    assert run_import(root) == 0
    again = capsys.readouterr().out
    assert "price book: unchanged" in again
    assert "5 unchanged" in again


def test_import_keeps_unconfirmed_and_does_not_fill_open_prices(
    tmp_path: Path, db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_kit(tmp_path / "private")
    book_path = root / "tenants" / TENANT / "pricebook.yaml"
    data = yaml.safe_load(book_path.read_text())
    data["confirmed_by_owner"] = False
    data["price_lists"][0]["materials"]["marble"] = {
        "thickness": "3cm",
        "min_cents_per_sq_ft": None,
        "max_cents_per_sq_ft": None,
    }
    book_path.write_text(yaml.safe_dump(data))
    assert run_import(root) == 0
    out = capsys.readouterr().out
    assert "marble band is empty" in out
    assert "confirmed_by_owner is false" in out
    stored = load_tenant_pricebook(get_settings(), TENANT)
    assert stored.confirmed_by_owner is False
    marble = stored.price_lists[0].materials["marble"]
    assert marble.min_cents_per_sq_ft is None and marble.max_cents_per_sq_ft is None


def test_database_book_equals_the_file_book_and_wins(tmp_path: Path, db: str) -> None:
    root = make_kit(tmp_path / "private")
    assert run_import(root) == 0
    from_file = load_pricebook(root, TENANT)
    empty = Settings(data_dir=tmp_path / "empty")
    assert load_tenant_pricebook(empty, TENANT) == from_file
    assert from_file.cost_plus is not None


def test_removed_brand_file_is_deleted_on_reimport(
    tmp_path: Path, db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = make_kit(tmp_path / "private")
    assert run_import(root) == 0
    (root / "tenants" / TENANT / "brand" / "mark.svg").unlink()
    assert run_import(root) == 0
    assert "1 removed" in capsys.readouterr().out
    factory = make_session_factory(make_engine(db))
    with open_tenant_session(factory, TENANT) as session:
        paths = set(session.scalars(select(TenantBrandFileRow.path)))
    assert "brand/mark.svg" not in paths
    assert "brand/Vera.ttf" in paths


@pytest.mark.parametrize(
    ("break_kit", "message"),
    [
        (lambda f: (f / "brand" / "Vera.ttf").unlink(), "heading_font_file 'Vera.ttf'"),
        (lambda f: (f / "brand" / "logo.png").unlink(), "logo_path 'logo.png'"),
        (lambda f: (f / "branding.yaml").unlink(), "branding.yaml is not in"),
        (lambda f: (f / "pricebook.yaml").unlink(), "pricebook.yaml is not in"),
        (
            lambda f: (f / "brand" / "big.png").write_bytes(b"0" * (2 * 1024 * 1024 + 1)),
            "the limit is",
        ),
        (
            lambda f: (f / "pricebook.yaml").write_text(
                (f / "pricebook.yaml").read_text().replace(f"tenant_id: {TENANT}", "tenant_id: x")
            ),
            "is for tenant 'x'",
        ),
        (
            lambda f: (f / "branding.yaml").write_text("company_name: [unclosed"),
            "not a valid brand",
        ),
        (lambda f: (f / "brand" / "Vera.ttf").write_bytes(b"not a font"), "could not be loaded"),
    ],
)
def test_bad_kits_are_refused_and_nothing_is_written(
    tmp_path: Path,
    db: str,
    capsys: pytest.CaptureFixture[str],
    break_kit,
    message: str,
) -> None:
    root = make_kit(tmp_path / "private")
    break_kit(root / "tenants" / TENANT)
    assert run_import(root) == 1
    assert message in capsys.readouterr().err
    factory = make_session_factory(make_engine(db))
    with open_tenant_session(factory, TENANT) as session:
        assert session.scalars(select(TenantPricebookRow)).first() is None
        assert session.scalars(select(TenantBrandFileRow)).first() is None


def test_font_registration_is_keyed_by_content(tmp_path: Path) -> None:
    first = tmp_path / "a" / "Manrope-Regular.ttf"
    second = tmp_path / "b" / "Manrope-Regular.ttf"
    same = tmp_path / "c" / "Manrope-Regular.ttf"
    for path, source in ((first, "Vera.ttf"), (second, "VeraBd.ttf"), (same, "Vera.ttf")):
        path.parent.mkdir()
        shutil.copy(FONT_DIR / source, path)
    key_first, key_second, key_same = (_register_font_file(p) for p in (first, second, same))
    assert key_first and key_second and key_first != key_second
    assert key_same == key_first
    assert pdfmetrics.getFont(key_first).face.name != pdfmetrics.getFont(key_second).face.name


def test_production_never_reads_files_for_config(
    tmp_path: Path, db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    dev = Settings(environment="development", data_dir=data)
    assert load_tenant_pricebook(dev, "example").tenant_id == "example"
    for hosted in (
        Settings(environment="production", data_dir=data),
        Settings(environment="development", data_dir=data),
    ):
        if hosted.environment == "development":
            monkeypatch.setenv("VERCEL", "1")
        assert hosted.database_config_required
        with pytest.raises(PricingConfigError, match="no price book"):
            load_tenant_pricebook(hosted, "example")
        with (
            pytest.raises(RenderError, match="no branding config"),
            tenant_brand(hosted, "example"),
        ):
            pass


def test_database_errors_surface_in_production_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tenants" / "example", data / "tenants" / "example")
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", "sqlite:////nonexistent/dir/x.db")
    monkeypatch.delenv("VERCEL", raising=False)
    get_settings.cache_clear()
    dispose_engine()
    try:
        dev = Settings(environment="development", data_dir=data)
        assert load_tenant_pricebook(dev, "example").tenant_id == "example"
        with pytest.raises(Exception, match="unable to open database file"):
            load_tenant_pricebook(Settings(environment="production", data_dir=data), "tenant-a")
    finally:
        dispose_engine()
        get_settings.cache_clear()


def _pdf_text(pdf: bytes) -> str:
    return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf)).pages)


def _body(tenant: str, **extra: object) -> dict:
    body = {
        "tenant_id": tenant,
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
    body.update(extra)
    return body


@pytest.fixture(params=["development", "production"])
def served(tmp_path: Path, db: str, monkeypatch: pytest.MonkeyPatch, request):
    """An app whose data folder has no tenant files at all. Config lives in the database."""
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR / "tax", data / "tax")
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(data))
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", request.param)
    get_settings.cache_clear()
    private = make_kit(tmp_path / "private")
    assert run_import(private) == 0
    catalog = parse_source("mont", FIXTURES / "example-mont-pricelist.txt")
    save_supplier_catalog(private, TENANT, "example-mont", catalog)
    keys: dict[str, str] = {}
    factory = make_session_factory(make_engine(db))
    with open_tenant_session(factory, TENANT) as session:
        import_supplier_catalogs(private, TENANT, session)
        keys[TENANT] = issue_api_key(session, TENANT, "test")[1]
    with open_tenant_session(factory, OTHER) as session:
        from stone_estimator.tenant_config import ensure_tenant

        ensure_tenant(session, OTHER)
        keys[OTHER] = issue_api_key(session, OTHER, "test")[1]
    invalidate_catalog_cache()
    with TestClient(create_app()) as client:
        yield client, keys
    invalidate_catalog_cache()


def test_quote_flow_runs_from_database_config_alone(served) -> None:
    client, keys = served
    headers = {"X-API-Key": keys[TENANT]}
    created = client.post("/v1/quotes", json=_body(TENANT), headers=headers)
    assert created.status_code == 201, created.text
    quote_id = created.json()["id"]
    assert client.post(f"/v1/quotes/{quote_id}/approve", headers=headers).status_code == 200
    pdf = client.get(f"/v1/quotes/{quote_id}/pdf", headers=headers)
    assert pdf.status_code == 200
    assert pdf.content.startswith(b"%PDF")
    assert "EXAMPLE COUNTERTOPS" in _pdf_text(pdf.content)


def test_keyed_cost_plus_uses_the_database_book_and_anonymous_stays_clean(served) -> None:
    client, keys = served
    cost_plus = _body(
        TENANT,
        pricing_mode="cost_plus",
        slab_unit_cost_cents=90_000,
        slab_count=2,
        rate_cents_per_sq_ft=None,
    )
    keyed = client.post("/v1/estimate/check", json=cost_plus, headers={"X-API-Key": keys[TENANT]})
    assert keyed.status_code == 200
    assert keyed.json()["internal_breakdown"]
    assert client.post("/v1/estimate/check", json=cost_plus).status_code == 403
    anonymous = client.post("/v1/estimate/check", json=_body(TENANT))
    assert anonymous.status_code == 200
    assert "internal_breakdown" not in anonymous.json()
    assert "cost_plus" not in anonymous.text


def test_good_better_best_still_works_from_database_config(served) -> None:
    client, _keys = served
    response = client.post(
        "/v1/estimate/check",
        json=_body(
            TENANT,
            material_category="granite",
            material_name="Example",
            customer_relationship="repeat",
        ),
    )
    assert response.status_code == 200
    options = response.json()["budget_options"]["options"]
    assert [o["tier"] for o in options] == ["good", "better", "best"]
    assert "internal_breakdown" not in response.text


def test_another_tenant_cannot_use_or_see_this_tenants_config(served) -> None:
    client, keys = served
    other = {"X-API-Key": keys[OTHER]}
    created = client.post("/v1/quotes", json=_body(OTHER), headers=other)
    assert created.status_code == 404
    assert "no price book" in created.json()["detail"]
    mismatch = client.post("/v1/quotes", json=_body(TENANT), headers=other)
    assert mismatch.status_code == 403
    assert client.get("/v1/quotes/1/pdf", headers=other).status_code == 404


def _set_brand_field(root: Path, field: str, value: str) -> None:
    path = root / "tenants" / TENANT / "branding.yaml"
    data = yaml.safe_load(path.read_text())
    data[field] = value
    path.write_text(yaml.safe_dump(data))


@pytest.mark.parametrize("field", ["logo_path", "heading_font_file", "body_bold_font_file"])
def test_absolute_path_outside_brand_is_refused_even_though_the_file_exists(
    tmp_path: Path, db: str, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    root = make_kit(tmp_path / "private")
    outside = tmp_path / "elsewhere" / "Outside.ttf"
    outside.parent.mkdir()
    shutil.copy(FONT_DIR / "Vera.ttf", outside)
    _set_brand_field(root, field, str(outside))
    assert run_import(root) == 1
    err = capsys.readouterr().err
    assert f"{field} {str(outside)!r}" in err
    assert "outside the brand folder" in err
    factory = make_session_factory(make_engine(db))
    with open_tenant_session(factory, TENANT) as session:
        assert session.scalars(select(TenantBrandFileRow)).first() is None


def test_dot_dot_traversal_is_refused(tmp_path: Path, db: str, capsys) -> None:
    root = make_kit(tmp_path / "private")
    shutil.copy(FONT_DIR / "Vera.ttf", root / "tenants" / TENANT / "Loose.ttf")
    _set_brand_field(root, "body_font_file", "../Loose.ttf")
    assert run_import(root, "--dry-run") == 1
    err = capsys.readouterr().err
    assert "body_font_file '../Loose.ttf'" in err
    assert "outside the brand folder" in err


def test_absolute_path_inside_brand_is_refused_as_unreadable_in_production(
    tmp_path: Path, db: str, capsys
) -> None:
    root = make_kit(tmp_path / "private")
    inside = root / "tenants" / TENANT / "brand" / "logo.png"
    _set_brand_field(root, "logo_path", str(inside))
    assert run_import(root) == 1
    assert "absolute path, which production cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("logo", ["logo.png", "brand/logo.png"])
def test_relative_in_brand_path_is_accepted(tmp_path: Path, db: str, logo: str) -> None:
    root = make_kit(tmp_path / "private")
    _set_brand_field(root, "logo_path", logo)
    assert run_import(root, "--dry-run") == 0
    assert run_import(root) == 0


def test_dry_run_reports_an_outside_path(tmp_path: Path, capsys) -> None:
    root = make_kit(tmp_path / "private")
    outside = tmp_path / "logo-elsewhere.png"
    shutil.copy(root / "tenants" / TENANT / "brand" / "logo.png", outside)
    _set_brand_field(root, "logo_path", str(outside))
    assert run_import(root, "--dry-run") == 1
    captured = capsys.readouterr()
    assert "import failed" in captured.err
    assert "dry run" not in captured.out


def test_production_logs_an_error_when_a_referenced_asset_is_missing(
    tmp_path: Path, db: str, caplog: pytest.LogCaptureFixture
) -> None:
    root = make_kit(tmp_path / "private")
    assert run_import(root) == 0
    factory = make_session_factory(make_engine(db))
    with open_tenant_session(factory, TENANT) as session:
        row = session.scalars(
            select(TenantBrandFileRow).where(TenantBrandFileRow.path == "brand/logo.png")
        ).one()
        session.delete(row)
    logging.getLogger("stone_estimator.tenant_config").disabled = False  # alembic's fileConfig
    with caplog.at_level("ERROR"), tenant_brand(get_settings(), TENANT):
        pass
    assert "missing referenced assets" in caplog.text
    assert "logo_path 'logo.png'" in caplog.text


def test_nul_in_asset_path_is_reported_not_raised(tmp_path: Path, capsys) -> None:
    root = make_kit(tmp_path / "private")
    _set_brand_field(root, "logo_path", "/tmp/bad\x00logo.png")
    assert run_import(root, "--dry-run") == 1
    assert "logo_path" in capsys.readouterr().err


def test_production_logs_a_legacy_absolute_path_that_exists_on_the_host(
    tmp_path: Path, db: str, caplog: pytest.LogCaptureFixture
) -> None:
    root = make_kit(tmp_path / "private")
    assert run_import(root) == 0
    outside = tmp_path / "logo-elsewhere.png"
    shutil.copy(root / "tenants" / TENANT / "brand" / "logo.png", outside)
    factory = make_session_factory(make_engine(db))
    with open_tenant_session(factory, TENANT) as session:
        row = session.scalars(
            select(TenantBrandFileRow).where(TenantBrandFileRow.path == "branding.yaml")
        ).one()
        data = yaml.safe_load(bytes(row.content))
        data["logo_path"] = str(outside)
        row.content = yaml.safe_dump(data).encode()
    logging.getLogger("stone_estimator.tenant_config").disabled = False
    with caplog.at_level("ERROR"), tenant_brand(get_settings(), TENANT):
        pass
    assert "missing referenced assets" in caplog.text
    assert "outside the brand folder" in caplog.text
