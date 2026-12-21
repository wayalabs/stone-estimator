"""job_type: the trade a quote belongs to. Stored, filterable, defaulted, and constrained."""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from stone_estimator.config import Settings, get_settings
from stone_estimator.db import Base, TenantRepository, create_tenant, make_engine
from stone_estimator.db.session import make_session_factory
from stone_estimator.main import create_app
from stone_estimator.pipeline.models import JobType, QuoteRequest
from stone_estimator.pipeline.pricing import price_quote
from tests.conftest import DATA_DIR, REPO_ROOT, make_request
from tests.test_api_quotes import World, _auth, _payload, world  # noqa: F401
from tests.test_web import _form

ALLOWED = {"countertops", "bathroom", "flooring", "general_remodel", "house_modification"}


def test_allowed_values_are_exactly_the_five_trades() -> None:
    assert {item.value for item in JobType} == ALLOWED


def test_request_defaults_to_countertops_and_rejects_unknown() -> None:
    assert make_request().job_type is JobType.COUNTERTOPS
    with pytest.raises(ValidationError):
        QuoteRequest.model_validate({**make_request().model_dump(mode="json"), "job_type": "roof"})


def test_old_snapshots_without_job_type_read_as_countertops() -> None:
    data = make_request().model_dump(mode="json")
    data.pop("job_type")
    assert QuoteRequest.model_validate(data).job_type is JobType.COUNTERTOPS


@pytest.fixture
def repo_session():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with make_session_factory(engine)() as session:
        create_tenant(session, "tenant-a", "A")
        create_tenant(session, "tenant-b", "B")
        yield session


def _priced(example_book, tax_table, tenant_id: str, job_type: JobType):
    book = example_book.model_copy(update={"tenant_id": tenant_id})
    return price_quote(make_request(tenant_id=tenant_id, job_type=job_type), book, tax_table)


def test_repository_stores_and_filters_by_job_type(repo_session, example_book, tax_table) -> None:
    a = TenantRepository(repo_session, "tenant-a")
    b = TenantRepository(repo_session, "tenant-b")
    a.add_quote(_priced(example_book, tax_table, "tenant-a", JobType.COUNTERTOPS))
    a.add_quote(_priced(example_book, tax_table, "tenant-a", JobType.BATHROOM))
    a.add_quote(_priced(example_book, tax_table, "tenant-a", JobType.BATHROOM))
    b.add_quote(_priced(example_book, tax_table, "tenant-b", JobType.BATHROOM))
    assert len(a.list_quotes()) == 3
    assert [r.job_type for r in a.list_quotes(JobType.BATHROOM)] == ["bathroom", "bathroom"]
    assert [r.job_type for r in a.list_quotes(JobType.COUNTERTOPS)] == ["countertops"]
    assert a.list_quotes(JobType.FLOORING) == []
    assert len(b.list_quotes(JobType.BATHROOM)) == 1


def test_database_refuses_an_unknown_job_type(repo_session) -> None:
    with pytest.raises(IntegrityError):
        repo_session.execute(
            text(
                "INSERT INTO quotes (tenant_id, status, job_type, total_cents, snapshot, "
                "created_at) VALUES ('tenant-a', 'draft', 'roofing', 1, '{}', CURRENT_TIMESTAMP)"
            )
        )


def test_api_saves_returns_and_filters_job_type(world: World) -> None:  # noqa: F811
    headers = _auth(world.keys["tenant-a"])
    default = world.client.post("/v1/quotes", headers=headers, json=_payload("tenant-a"))
    assert default.status_code == 201
    assert default.json()["job_type"] == "countertops"
    assert default.json()["quote"]["request"]["job_type"] == "countertops"
    floor = world.client.post(
        "/v1/quotes", headers=headers, json=_payload("tenant-a", job_type="flooring")
    )
    assert floor.json()["job_type"] == "flooring"

    everything = world.client.get("/v1/quotes", headers=headers).json()
    assert [q["job_type"] for q in everything] == ["countertops", "flooring"]
    only = world.client.get("/v1/quotes?job_type=flooring", headers=headers).json()
    assert [q["id"] for q in only] == [floor.json()["id"]]
    assert world.client.get("/v1/quotes?job_type=bathroom", headers=headers).json() == []
    assert world.client.get("/v1/quotes?job_type=roof", headers=headers).status_code == 422
    bad = world.client.post(
        "/v1/quotes", headers=headers, json=_payload("tenant-a", job_type="roof")
    )
    assert bad.status_code == 422


def test_filter_never_crosses_tenants(world: World) -> None:  # noqa: F811
    world.client.post(
        "/v1/quotes",
        headers=_auth(world.keys["tenant-a"]),
        json=_payload("tenant-a", job_type="bathroom"),
    )
    other = world.client.get("/v1/quotes?job_type=bathroom", headers=_auth(world.keys["tenant-b"]))
    assert other.json() == []


def _alembic(tmp_path: Path) -> tuple[Config, str]:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg, url


def test_migration_defaults_existing_rows_and_is_reversible(tmp_path: Path) -> None:
    cfg, url = _alembic(tmp_path)
    command.upgrade(cfg, "e7a3b9d15c24")
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (id, name, created_at) VALUES ('t', 'T', CURRENT_TIMESTAMP)")
        )
        conn.execute(
            text(
                "INSERT INTO quotes (tenant_id, status, total_cents, snapshot, created_at) "
                "VALUES ('t', 'draft', 100, '{}', CURRENT_TIMESTAMP)"
            )
        )
    command.upgrade(cfg, "head")
    with engine.begin() as conn:
        assert conn.execute(text("SELECT job_type FROM quotes")).scalar_one() == "countertops"
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    "INSERT INTO quotes (tenant_id, status, job_type, total_cents, snapshot, "
                    "created_at) VALUES ('t', 'draft', 'roof', 1, '{}', CURRENT_TIMESTAMP)"
                )
            )
    names = {i["name"] for i in inspect(engine).get_indexes("quotes")}
    assert "ix_quotes_tenant_job_type" in names
    command.downgrade(cfg, "e7a3b9d15c24")
    engine.dispose()
    engine = make_engine(url)
    assert "job_type" not in {c["name"] for c in inspect(engine).get_columns("quotes")}
    with engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM quotes")).scalar_one() == 1


def test_models_and_migration_agree_on_the_value_set() -> None:
    from migrations.versions import f3c8a1d27b90_quote_job_type as migration

    assert set(migration.JOB_TYPES) == ALLOWED


def _client() -> TestClient:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(data_dir=DATA_DIR)
    return TestClient(app)


def test_form_has_the_selector_and_keeps_the_choice() -> None:
    page = _client().get("/estimate").text
    assert '<option value="countertops"' in page
    assert '<option value="bathroom"' in page
    for value in ("flooring", "general_remodel", "house_modification"):
        assert f'<option value="{value}"' not in page
    assert '<option value="countertops" selected' in page
    posted = _client().post(
        "/estimate", data=_form(job_type="bathroom"), headers={"Origin": "http://testserver"}
    )
    assert posted.status_code == 200
    assert '<option value="bathroom" selected' in posted.text
    assert '"job_type": "bathroom"' in posted.text


def test_form_rejects_an_unknown_job_type() -> None:
    posted = _client().post(
        "/estimate", data=_form(job_type="roof"), headers={"Origin": "http://testserver"}
    )
    assert posted.status_code == 422
    assert "Choose a job type." in posted.text


def test_form_rejects_non_stone_job_types() -> None:
    posted = _client().post(
        "/estimate", data=_form(job_type="flooring"), headers={"Origin": "http://testserver"}
    )
    assert posted.status_code == 422
    assert "Choose a job type." in posted.text
