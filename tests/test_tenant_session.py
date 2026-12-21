"""Tenant binding on SQLite, where row-level security is not available.

Postgres coverage lives in test_postgres_rls.py and is skipped without a server.
"""

from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from stone_estimator.config import get_settings
from stone_estimator.db import bind_tenant, make_engine, make_session_factory
from stone_estimator.db.deps import get_db
from stone_estimator.db.models import tenant_scoped_table_names
from stone_estimator.db.repository import TenantRepository
from stone_estimator.db.session import dispose_engine, validate_tenant_id
from stone_estimator.main import create_app
from tests.conftest import REPO_ROOT


def test_validate_tenant_id_rejects_unsafe_values() -> None:
    assert validate_tenant_id("tenant-a") == "tenant-a"
    assert validate_tenant_id("t001") == "t001"
    for bad in ("", "tenant a", "a;drop", "tenant'a", "a" * 65, "../x"):
        try:
            validate_tenant_id(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_repository_refuses_session_bound_to_another_tenant() -> None:
    engine = make_engine("sqlite:///:memory:")
    session = make_session_factory(engine)()
    try:
        bind_tenant(session, "tenant-a")
        TenantRepository(session, "tenant-a")
        with pytest.raises(PermissionError):
            TenantRepository(session, "tenant-b")
    finally:
        session.close()
        engine.dispose()


def test_request_session_is_tenant_bound(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    get_settings.cache_clear()
    dispose_engine()
    try:
        app = create_app()
        assert app.state.get_db is get_db

        @app.get("/_tenant-probe")
        def probe(session: Annotated[Session, Depends(get_db)]) -> dict[str, str]:
            session.execute(text("SELECT 1"))
            return {"tenant_id": session.info["tenant_id"]}

        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            missing = client.get("/_tenant-probe")
            assert missing.status_code == 400
            invalid = client.get("/_tenant-probe", headers={"X-Tenant-Id": "tenant a"})
            assert invalid.status_code == 400
            first = client.get("/_tenant-probe", headers={"X-Tenant-Id": "tenant-a"})
            second = client.get("/_tenant-probe", headers={"X-Tenant-Id": "tenant-b"})
        assert first.status_code == 200
        assert first.json() == {"tenant_id": "tenant-a"}
        assert second.json() == {"tenant_id": "tenant-b"}
    finally:
        dispose_engine()
        get_settings.cache_clear()


def test_rls_migration_names_every_tenant_table() -> None:
    versions = sorted((REPO_ROOT / "migrations" / "versions").glob("*.py"))
    assert versions
    by_name = {path.name: path.read_text(encoding="utf-8") for path in versions}
    original = next(text for name, text in by_name.items() if "postgres_row_level_security" in name)
    assert "FORCE ROW LEVEL SECURITY" in original
    assert "app.tenant_id" in original
    assert "NOBYPASSRLS" in original
    assert "customers" in original and "quotes" in original
    later = next(text for name, text in by_name.items() if "api_keys" in name)
    assert "api_keys" in later
    assert "FORCE ROW LEVEL SECURITY" in later
    assert "app.tenant_id" in later
    covered = "\n".join(by_name.values())
    for name in tenant_scoped_table_names():
        assert name in covered
    later_users = next(text for name, text in by_name.items() if "shop_users" in name)
    assert "FORCE ROW LEVEL SECURITY" in later_users
    assert "app.tenant_id" in later_users
    later_reset = next(text for name, text in by_name.items() if "password_reset_tokens" in name)
    assert "FORCE ROW LEVEL SECURITY" in later_reset
    assert "app.tenant_id" in later_reset
    assert "app.reset_token_hash" in later_reset
    later_billing = next(text for name, text in by_name.items() if "tenant_billing" in name)
    assert "FORCE ROW LEVEL SECURITY" in later_billing
    assert "app.tenant_id" in later_billing
    assert "app.stripe_customer_id" in later_billing
    assert set(tenant_scoped_table_names()) == {
        "api_keys",
        "customers",
        "password_reset_tokens",
        "quotes",
        "shop_users",
        "supplier_catalogs",
        "tenant_billing",
        "tenant_brand_files",
        "tenant_pricebooks",
    }
