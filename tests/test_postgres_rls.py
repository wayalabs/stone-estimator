"""Postgres row-level security, bypassing the repository.

Skipped when STONE_ESTIMATOR_TEST_DATABASE_URL is unset or Postgres is unreachable.
That URL must be a superuser (or another role that can create roles and databases).
The tests create a temporary database and a temporary app role, then drop both.
"""

import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated

import pytest
from alembic import command
from alembic.config import Config
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from stone_estimator.config import get_settings
from stone_estimator.db.deps import get_db
from stone_estimator.db.models import QuoteRow, tenant_scoped_table_names
from stone_estimator.db.session import (
    dispose_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.main import create_app
from stone_estimator.sql_ident import require_ident
from tests.conftest import REPO_ROOT

pytest.importorskip("psycopg")

pytestmark = pytest.mark.postgres

_ADMIN_URL = os.environ.get("STONE_ESTIMATOR_TEST_DATABASE_URL")
if not _ADMIN_URL:
    pytest.skip(
        "STONE_ESTIMATOR_TEST_DATABASE_URL is not set",
        allow_module_level=True,
    )


@dataclass
class Postgres:
    admin: Engine
    app: Engine
    app_url: str
    role: str
    name: str
    alembic: Config


def _postgres_url(url: URL) -> URL:
    if not url.drivername.startswith("postgresql"):
        pytest.skip("STONE_ESTIMATOR_TEST_DATABASE_URL is not a postgresql URL")
    return url.set(drivername="postgresql+psycopg")


def _render(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def _reachable(url: URL) -> bool:
    engine = create_engine(_render(url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
    finally:
        engine.dispose()


def _alembic_config(url: str) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def _set_password(admin: Engine, role: str, password: str) -> None:
    with admin.begin() as conn:
        statement = conn.execute(
            text(
                "SELECT format("
                "'ALTER ROLE %I PASSWORD %L', "
                "CAST(:role AS text), CAST(:password AS text))"
            ),
            {"role": role, "password": password},
        ).scalar_one()
        conn.execute(text(statement))


def _create_database(maint: Engine, name: str) -> None:
    with maint.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))


def _drop_database(maint: Engine, name: str) -> None:
    with maint.connect() as conn:
        conn.execute(
            text(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = :name AND pid <> pg_backend_pid()
                """
            ),
            {"name": name},
        )
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))


@pytest.fixture(scope="module")
def pg() -> Iterator[Postgres]:
    admin_url = _postgres_url(make_url(_ADMIN_URL))
    maint_url = admin_url.set(database="postgres")
    if not _reachable(maint_url):
        pytest.skip("Postgres is not reachable; RLS integration tests skipped")

    role = require_ident(f"stone_rls_{secrets.token_hex(4)}")
    password = secrets.token_hex(16)
    dbname = f"stone_rls_{secrets.token_hex(4)}"
    os.environ["STONE_ESTIMATOR_APP_DB_ROLE"] = role
    get_settings.cache_clear()

    maint = create_engine(_render(maint_url), poolclass=NullPool, isolation_level="AUTOCOMMIT")
    admin = create_engine(
        _render(admin_url.set(database=dbname)),
        poolclass=NullPool,
    )
    app_url = admin_url.set(database=dbname, username=role, password=password)
    app = create_engine(_render(app_url), poolclass=NullPool)
    try:
        _create_database(maint, dbname)
        cfg = _alembic_config(_render(admin_url.set(database=dbname)))
        command.upgrade(cfg, "head")
        _set_password(admin, role, password)
        yield Postgres(
            admin=admin,
            app=app,
            app_url=_render(app_url),
            role=role,
            name=dbname,
            alembic=cfg,
        )
    finally:
        app.dispose()
        admin.dispose()
        _drop_database(maint, dbname)
        with maint.connect() as conn:
            conn.execute(text(f"DROP ROLE IF EXISTS {role}"))
        maint.dispose()
        os.environ.pop("STONE_ESTIMATOR_APP_DB_ROLE", None)
        get_settings.cache_clear()
        dispose_engine()


@dataclass
class Seed:
    customer_ids: dict[str, int]


@pytest.fixture
def seed(pg: Postgres) -> Iterator[Seed]:
    with pg.admin.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO tenants (id, name, created_at) VALUES
                    ('tenant-a', 'Tenant A', CURRENT_TIMESTAMP),
                    ('tenant-b', 'Tenant B', CURRENT_TIMESTAMP)
                """
            )
        )
        rows = conn.execute(
            text(
                """
                INSERT INTO customers (tenant_id, name, created_at) VALUES
                    ('tenant-a', 'A customer', CURRENT_TIMESTAMP),
                    ('tenant-b', 'B customer', CURRENT_TIMESTAMP)
                RETURNING tenant_id, id
                """
            )
        ).all()
        ids = {row.tenant_id: row.id for row in rows}
        conn.execute(
            text(
                """
                INSERT INTO quotes (
                    tenant_id, customer_id, status, total_cents, snapshot, created_at
                ) VALUES
                    ('tenant-a', :a_id, 'draft', 100, CAST('{}' AS json), CURRENT_TIMESTAMP),
                    ('tenant-b', :b_id, 'draft', 200, CAST('{}' AS json), CURRENT_TIMESTAMP)
                """
            ),
            {"a_id": ids["tenant-a"], "b_id": ids["tenant-b"]},
        )
    yield Seed(customer_ids=ids)
    with pg.admin.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE stripe_webhook_events, tenant_billing, password_reset_tokens, "
                "shop_users, api_keys, quotes, customers, "
                "tenant_pricebooks, tenant_brand_files, tenants RESTART IDENTITY CASCADE"
            )
        )


def test_policies_forced_for_non_owner_app_role(pg: Postgres) -> None:
    with pg.admin.connect() as conn:
        flags = conn.execute(
            text(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                       pg_get_userbyid(c.relowner) AS owner
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind = 'r'
                  AND c.relname IN ('api_keys', 'customers', 'quotes', 'tenants')
                """
            )
        ).all()
        role = conn.execute(
            text(
                """
                SELECT rolsuper, rolbypassrls
                FROM pg_roles
                WHERE rolname = :role
                """
            ),
            {"role": pg.role},
        ).one()
    assert len(flags) == 4
    for row in flags:
        assert row.relrowsecurity is True
        assert row.relforcerowsecurity is True
        assert row.owner != pg.role
    assert role.rolsuper is False
    assert role.rolbypassrls is False

    with pg.app.connect() as conn:
        current = conn.execute(text("SELECT current_user")).scalar_one()
        assert current == pg.role
        with pytest.raises(DBAPIError):
            conn.execute(text("ALTER TABLE customers DISABLE ROW LEVEL SECURITY"))


def test_raw_sql_cannot_read_another_tenant(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.app.connect() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', 'tenant-a', true)"))
        customers = conn.execute(text("SELECT tenant_id, name FROM customers ORDER BY name")).all()
        quotes = conn.execute(text("SELECT tenant_id, total_cents FROM quotes")).all()
        tenants = conn.execute(text("SELECT id FROM tenants")).scalars().all()
    assert customers == [("tenant-a", "A customer")]
    assert quotes == [("tenant-a", 100)]
    assert tenants == ["tenant-a"]


def _bound(engine: Engine, tenant_id: str):
    conn = engine.connect()
    conn.execute(
        text("SELECT set_config('app.tenant_id', CAST(:tenant_id AS text), true)"),
        {"tenant_id": tenant_id},
    )
    return conn


def test_api_keys_follow_tenant_rls(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.admin.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO api_keys (
                    tenant_id, name, key_hash, key_prefix, created_at
                ) VALUES
                    ('tenant-a', 'a', 'hash-a', 'pref-a', CURRENT_TIMESTAMP),
                    ('tenant-b', 'b', 'hash-b', 'pref-b', CURRENT_TIMESTAMP)
                """
            )
        )
    with _bound(pg.app, "tenant-a") as conn:
        rows = conn.execute(text("SELECT tenant_id, name FROM api_keys ORDER BY name")).all()
        assert rows == [("tenant-a", "a")]
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO api_keys (
                        tenant_id, name, key_hash, key_prefix, created_at
                    ) VALUES (
                        'tenant-b', 'smuggled', 'hash-x', 'pref-x', CURRENT_TIMESTAMP
                    )
                    """
                )
            )
    with pg.admin.connect() as conn:
        names = conn.execute(text("SELECT tenant_id, name FROM api_keys ORDER BY tenant_id")).all()
    assert names == [("tenant-a", "a"), ("tenant-b", "b")]


def test_tenant_config_tables_follow_tenant_rls(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.admin.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO tenant_pricebooks (tenant_id, payload, sha256, imported_at) VALUES
                    ('tenant-a', CAST('{"who": "a"}' AS json), 'a', CURRENT_TIMESTAMP),
                    ('tenant-b', CAST('{"who": "b"}' AS json), 'b', CURRENT_TIMESTAMP)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO tenant_brand_files
                    (tenant_id, path, content, sha256, size_bytes, imported_at) VALUES
                    ('tenant-a', 'branding.yaml', 'a', 'a', 1, CURRENT_TIMESTAMP),
                    ('tenant-b', 'branding.yaml', 'b', 'b', 1, CURRENT_TIMESTAMP)
                """
            )
        )
    with _bound(pg.app, "tenant-a") as conn:
        books = conn.execute(text("SELECT tenant_id FROM tenant_pricebooks")).scalars().all()
        files = conn.execute(text("SELECT tenant_id FROM tenant_brand_files")).scalars().all()
        assert books == ["tenant-a"]
        assert files == ["tenant-a"]
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO tenant_pricebooks (tenant_id, payload, sha256, imported_at)
                    VALUES ('tenant-b', CAST('{}' AS json), 'x', CURRENT_TIMESTAMP)
                    """
                )
            )
    with _bound(pg.app, "tenant-a") as conn:
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO tenant_brand_files
                        (tenant_id, path, content, sha256, size_bytes, imported_at)
                    VALUES ('tenant-b', 'brand/x.png', 'x', 'x', 1, CURRENT_TIMESTAMP)
                    """
                )
            )
    with _bound(pg.app, "tenant-a") as conn:
        conn.execute(text("UPDATE tenant_pricebooks SET sha256 = 'changed'"))
        conn.execute(text("DELETE FROM tenant_brand_files"))
        conn.commit()
    with pg.admin.connect() as conn:
        left = conn.execute(
            text("SELECT tenant_id, sha256 FROM tenant_pricebooks ORDER BY tenant_id")
        ).all()
        files = conn.execute(text("SELECT tenant_id FROM tenant_brand_files")).scalars().all()
    assert left == [("tenant-a", "changed"), ("tenant-b", "b")]
    assert files == ["tenant-b"]


def test_app_role_can_insert_only_its_bound_tenant(pg: Postgres) -> None:
    with _bound(pg.app, "tenant-c") as conn:
        conn.execute(
            text(
                """
                INSERT INTO tenants (id, name, created_at)
                VALUES ('tenant-c', 'Tenant C', CURRENT_TIMESTAMP)
                """
            )
        )
        seen = conn.execute(text("SELECT id FROM tenants")).scalars().all()
        assert seen == ["tenant-c"]
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO tenants (id, name, created_at)
                    VALUES ('tenant-d', 'No', CURRENT_TIMESTAMP)
                    """
                )
            )
    with pg.admin.begin() as conn:
        conn.execute(text("DELETE FROM tenants WHERE id = 'tenant-c'"))


def test_raw_sql_cannot_write_another_tenant(pg: Postgres, seed: Seed) -> None:
    del seed
    with _bound(pg.app, "tenant-a") as conn:
        updated = conn.execute(
            text("UPDATE customers SET name = 'hacked' WHERE tenant_id = 'tenant-b'")
        )
        deleted = conn.execute(text("DELETE FROM customers WHERE tenant_id = 'tenant-b'"))
        assert updated.rowcount == 0
        assert deleted.rowcount == 0

    with _bound(pg.app, "tenant-a") as conn:
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO customers (tenant_id, name, created_at)
                    VALUES ('tenant-b', 'smuggled', CURRENT_TIMESTAMP)
                    """
                )
            )

    with _bound(pg.app, "tenant-a") as conn:
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    UPDATE customers
                    SET tenant_id = 'tenant-b'
                    WHERE tenant_id = 'tenant-a'
                    """
                )
            )

    with pg.admin.connect() as conn:
        names = conn.execute(text("SELECT tenant_id, name FROM customers ORDER BY tenant_id")).all()
    assert names == [("tenant-a", "A customer"), ("tenant-b", "B customer")]


def test_raw_sql_cannot_link_another_tenants_customer(pg: Postgres, seed: Seed) -> None:
    other = seed.customer_ids["tenant-b"]
    own = seed.customer_ids["tenant-a"]
    with pg.app.connect() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', 'tenant-a', true)"))
        conn.execute(
            text(
                """
                INSERT INTO quotes (
                    tenant_id, customer_id, status, total_cents, snapshot, created_at
                ) VALUES (
                    'tenant-a', :customer_id, 'draft', 150, CAST('{}' AS json), CURRENT_TIMESTAMP
                )
                """
            ),
            {"customer_id": own},
        )
        with pytest.raises(IntegrityError):
            conn.execute(
                text(
                    """
                    INSERT INTO quotes (
                        tenant_id, customer_id, status, total_cents, snapshot, created_at
                    ) VALUES (
                        'tenant-a', :customer_id, 'draft', 150,
                        CAST('{}' AS json), CURRENT_TIMESTAMP
                    )
                    """
                ),
                {"customer_id": other},
            )

    with _bound(pg.app, "tenant-a") as conn:
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO quotes (
                        tenant_id, customer_id, status, total_cents, snapshot, created_at
                    ) VALUES (
                        'tenant-b', :customer_id, 'draft', 150,
                        CAST('{}' AS json), CURRENT_TIMESTAMP
                    )
                    """
                ),
                {"customer_id": other},
            )


def test_unset_tenant_setting_fails_closed(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.app.connect() as conn:
        assert conn.execute(text("SELECT id FROM customers")).all() == []
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO customers (tenant_id, name, created_at)
                    VALUES ('tenant-a', 'no setting', CURRENT_TIMESTAMP)
                    """
                )
            )


def test_set_local_clears_after_commit(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.app.connect() as conn:
        trans = conn.begin()
        conn.execute(text("SELECT set_config('app.tenant_id', 'tenant-a', true)"))
        trans.commit()
        value = conn.execute(text("SELECT current_setting('app.tenant_id', true)")).scalar()
    assert value in (None, "")


def test_unbound_session_refuses_to_query(pg: Postgres) -> None:
    session = make_session_factory(pg.app)()
    try:
        with pytest.raises(RuntimeError, match="not tenant-bound"):
            session.execute(text("SELECT 1"))
    finally:
        session.close()


def test_consecutive_sessions_do_not_leak_tenants(pg: Postgres, seed: Seed) -> None:
    del seed
    factory = make_session_factory(pg.app)
    with open_tenant_session(factory, "tenant-a") as session:
        assert session.execute(text("SELECT name FROM customers")).scalars().all() == ["A customer"]
    with open_tenant_session(factory, "tenant-b") as session:
        assert session.execute(text("SELECT name FROM customers")).scalars().all() == ["B customer"]


def test_force_rls_applies_to_non_superuser_owner(pg: Postgres, seed: Seed) -> None:
    del seed
    owner = require_ident(f"{pg.role}_owner")
    tables = (
        "api_keys",
        "customers",
        "password_reset_tokens",
        "quotes",
        "shop_users",
        "supplier_catalogs",
        "tenant_billing",
        "tenant_brand_files",
        "tenant_pricebooks",
        "tenants",
    )
    previous: dict[str, str] = {}
    with pg.admin.begin() as conn:
        conn.execute(
            text(f"CREATE ROLE {owner} NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE")
        )
        conn.execute(text(f"GRANT {owner} TO CURRENT_USER"))
        # Postgres 15+ (and managed hosts like Neon, where the admin is not a
        # superuser) need CREATE on the schema to hand a table to a new owner.
        conn.execute(text(f"GRANT CREATE ON SCHEMA public TO {owner}"))
        for table in tables:
            previous[table] = conn.execute(
                text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = :table"),
                {"table": table},
            ).scalar_one()
            conn.execute(text(f"ALTER TABLE {table} OWNER TO {owner}"))
    try:
        with pg.admin.connect() as conn:
            trans = conn.begin()
            conn.execute(text(f"SET LOCAL ROLE {owner}"))
            assert conn.execute(text("SELECT count(*) FROM customers")).scalar_one() == 0
            with pytest.raises(DBAPIError, match="row-level security"):
                conn.execute(
                    text(
                        """
                        INSERT INTO customers (tenant_id, name, created_at)
                        VALUES ('tenant-a', 'owner insert', CURRENT_TIMESTAMP)
                        """
                    )
                )
            trans.rollback()
    finally:
        with pg.admin.begin() as conn:
            for table, owner_name in previous.items():
                restored = require_ident(owner_name)
                conn.execute(text(f"ALTER TABLE {table} OWNER TO {restored}"))
            conn.execute(text(f"REVOKE CREATE ON SCHEMA public FROM {owner}"))
            conn.execute(text(f"REVOKE {owner} FROM CURRENT_USER"))
            conn.execute(text(f"DROP ROLE IF EXISTS {owner}"))


def test_models_round_trip_under_rls(pg: Postgres, seed: Seed) -> None:
    factory = make_session_factory(pg.app)
    with open_tenant_session(factory, "tenant-a") as session:
        session.add(
            QuoteRow(
                tenant_id="tenant-a",
                customer_id=seed.customer_ids["tenant-a"],
                total_cents=150,
                snapshot={"marker": "synthetic"},
                status="draft",
            )
        )
    with open_tenant_session(factory, "tenant-a") as session:
        rows = list(session.scalars(select(QuoteRow)))
    assert {row.total_cents for row in rows} == {100, 150}
    assert all(row.tenant_id == "tenant-a" for row in rows)
    assert any(row.snapshot == {"marker": "synthetic"} for row in rows)
    assert all(row.created_at is not None for row in rows)


def test_request_binds_tenant_and_hides_other_rows(pg: Postgres, seed: Seed, monkeypatch) -> None:
    del seed
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", pg.app_url)
    monkeypatch.setenv("STONE_ESTIMATOR_APP_DB_ROLE", pg.role)
    get_settings.cache_clear()
    dispose_engine()
    try:
        app = create_app()

        @app.get("/_tenant-probe")
        def probe(session: Annotated[Session, Depends(get_db)]) -> dict[str, object]:
            setting = session.execute(
                text("SELECT current_setting('app.tenant_id', true)")
            ).scalar_one()
            tenants = session.execute(text("SELECT tenant_id FROM customers")).scalars().all()
            return {"setting": setting, "tenants": tenants}

        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/_tenant-probe").status_code == 400
            seen = client.get("/_tenant-probe", headers={"X-Tenant-Id": "tenant-a"})
        assert seen.status_code == 200
        assert seen.json() == {"setting": "tenant-a", "tenants": ["tenant-a"]}
    finally:
        dispose_engine()
        get_settings.cache_clear()


def test_import_as_app_role_then_production_reads_only_the_database(
    pg: Postgres, seed: Seed, monkeypatch, tmp_path
) -> None:
    del seed
    from stone_estimator.import_tenant_config import main as import_main
    from stone_estimator.tenant_config import load_tenant_pricebook, tenant_brand
    from tests.test_tenant_config import make_kit

    root = make_kit(tmp_path / "private", "tenant-a")
    monkeypatch.setenv("STONE_ESTIMATOR_DATABASE_URL", pg.app_url)
    monkeypatch.setenv("STONE_ESTIMATOR_APP_DB_ROLE", pg.role)
    monkeypatch.setenv("STONE_ESTIMATOR_ENVIRONMENT", "production")
    monkeypatch.setenv("STONE_ESTIMATOR_DATA_DIR", str(tmp_path / "no-files"))
    get_settings.cache_clear()
    dispose_engine()
    try:
        assert import_main(["--tenant", "tenant-a", "--data-dir", str(root)]) == 0
        assert import_main(["--tenant", "tenant-a", "--data-dir", str(root)]) == 0
        settings = get_settings()
        assert settings.database_config_required
        assert load_tenant_pricebook(settings, "tenant-a").cost_plus is not None
        with tenant_brand(settings, "tenant-a") as (brand, brand_dir):
            assert brand.logo_path == "logo.png"
            assert (brand_dir / "brand" / "Vera.ttf").is_file()
        with pytest.raises(Exception, match="no price book"):
            load_tenant_pricebook(settings, "tenant-b")
    finally:
        dispose_engine()
        get_settings.cache_clear()


def test_job_type_defaults_and_is_constrained_on_postgres(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.admin.begin() as conn:
        types = conn.execute(text("SELECT DISTINCT job_type FROM quotes")).scalars().all()
    assert types == ["countertops"]
    with pytest.raises(IntegrityError), pg.admin.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO quotes (tenant_id, status, job_type, total_cents, snapshot, "
                "created_at) VALUES ('tenant-a', 'draft', 'roofing', 1, CAST('{}' AS json), "
                "CURRENT_TIMESTAMP)"
            )
        )


def test_password_reset_tokens_follow_tenant_rls_and_hash_lookup(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.admin.begin() as conn:
        users = conn.execute(
            text(
                """
                INSERT INTO shop_users (
                    tenant_id, email, password_hash, is_active, created_at
                ) VALUES
                    ('tenant-a', 'a@example.com', 'scrypt$1', true, CURRENT_TIMESTAMP),
                    ('tenant-b', 'b@example.com', 'scrypt$1', true, CURRENT_TIMESTAMP)
                RETURNING tenant_id, id
                """
            )
        ).all()
        ids = {row.tenant_id: row.id for row in users}
        hash_a = "a" * 64
        hash_b = "b" * 64
        conn.execute(
            text(
                """
                INSERT INTO password_reset_tokens (
                    tenant_id, user_id, token_hash, expires_at, created_at
                ) VALUES
                    ('tenant-a', :a_id, :hash_a,
                     CURRENT_TIMESTAMP + interval '30 minutes', CURRENT_TIMESTAMP),
                    ('tenant-b', :b_id, :hash_b,
                     CURRENT_TIMESTAMP + interval '30 minutes', CURRENT_TIMESTAMP)
                """
            ),
            {
                "a_id": ids["tenant-a"],
                "b_id": ids["tenant-b"],
                "hash_a": hash_a,
                "hash_b": hash_b,
            },
        )
    with pg.app.connect() as conn:
        conn.execute(
            text("SELECT set_config('app.reset_token_hash', CAST(:digest AS text), true)"),
            {"digest": hash_a},
        )
        rows = conn.execute(text("SELECT tenant_id, token_hash FROM password_reset_tokens")).all()
        assert rows == [("tenant-a", hash_a)]
        # Hash lookup is SELECT-only. An UPDATE with no tenant setting matches no
        # writable rows; Postgres does not raise, it simply changes nothing.
        updated = conn.execute(
            text(
                """
                UPDATE password_reset_tokens
                SET used_at = CURRENT_TIMESTAMP
                WHERE token_hash = :digest
                """
            ),
            {"digest": hash_a},
        )
        assert updated.rowcount == 0
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO password_reset_tokens (
                        tenant_id, user_id, token_hash, expires_at, created_at
                    ) VALUES (
                        'tenant-a', :user_id, :digest,
                        CURRENT_TIMESTAMP + interval '30 minutes', CURRENT_TIMESTAMP
                    )
                    """
                ),
                {"user_id": ids["tenant-a"], "digest": "d" * 64},
            )
    with pg.admin.connect() as conn:
        unused = conn.execute(
            text("SELECT used_at FROM password_reset_tokens WHERE token_hash = :digest"),
            {"digest": hash_a},
        ).scalar_one()
        assert unused is None
    with _bound(pg.app, "tenant-a") as conn:
        seen = conn.execute(text("SELECT tenant_id FROM password_reset_tokens")).scalars().all()
        assert seen == ["tenant-a"]
        with pytest.raises(DBAPIError, match="row-level security"):
            conn.execute(
                text(
                    """
                    INSERT INTO password_reset_tokens (
                        tenant_id, user_id, token_hash, expires_at, created_at
                    ) VALUES (
                        'tenant-b', :user_id,
                        :digest,
                        CURRENT_TIMESTAMP + interval '30 minutes', CURRENT_TIMESTAMP
                    )
                    """
                ),
                {"user_id": ids["tenant-b"], "digest": "c" * 64},
            )


def test_alembic_downgrade_removes_policies_and_upgrade_restores_them(pg: Postgres) -> None:
    def policies(engine: Engine) -> set[str]:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT c.relname
                    FROM pg_policy p
                    JOIN pg_class c ON c.oid = p.polrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND p.polname = 'tenant_isolation'
                    """
                )
            ).scalars()
            return set(rows)

    assert policies(pg.admin) == {
        "api_keys",
        "customers",
        "password_reset_tokens",
        "quotes",
        "shop_users",
        "supplier_catalogs",
        "tenant_billing",
        "tenant_brand_files",
        "tenant_pricebooks",
        "tenants",
    }
    command.downgrade(pg.alembic, "3e3bb823c292")
    try:
        assert policies(pg.admin) == set()
        tables = set(inspect(pg.admin).get_table_names())
        assert {"tenants", "customers", "quotes"} <= tables
        assert "api_keys" not in tables
        assert "supplier_catalogs" not in tables
        assert "tenant_pricebooks" not in tables
        assert "tenant_brand_files" not in tables
        assert "shop_users" not in tables
        assert "password_reset_tokens" not in tables
        assert "tenant_billing" not in tables
        assert "stripe_webhook_events" not in tables
        command.downgrade(pg.alembic, "base")
        assert set(inspect(pg.admin).get_table_names()) <= {"alembic_version"}
    finally:
        command.upgrade(pg.alembic, "head")
    assert policies(pg.admin) == {
        "api_keys",
        "customers",
        "password_reset_tokens",
        "quotes",
        "shop_users",
        "supplier_catalogs",
        "tenant_billing",
        "tenant_brand_files",
        "tenant_pricebooks",
        "tenants",
    }
    assert set(tenant_scoped_table_names()) <= policies(pg.admin)


def test_tenant_billing_follows_rls_and_stripe_lookup(pg: Postgres, seed: Seed) -> None:
    del seed
    with pg.admin.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO tenant_billing (
                    tenant_id, plan_status, quote_credits, stripe_customer_id,
                    stripe_subscription_id, created_at, updated_at
                ) VALUES
                    ('tenant-a', 'free', 0, 'cus_a', 'sub_a', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                    ('tenant-b', 'pro', 0, 'cus_b', 'sub_b', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """
            )
        )
    with pg.app.connect() as conn:
        rows = conn.execute(text("SELECT tenant_id FROM tenant_billing")).all()
        assert rows == []
        conn.execute(text("SELECT set_config('app.tenant_id', 'tenant-a', true)"))
        visible = conn.execute(text("SELECT tenant_id FROM tenant_billing")).scalars().all()
        assert visible == ["tenant-a"]
        conn.execute(
            text("UPDATE tenant_billing SET quote_credits = 3 WHERE tenant_id = 'tenant-b'")
        )
        credits_b = conn.execute(
            text("SELECT quote_credits FROM tenant_billing WHERE tenant_id = 'tenant-b'")
        ).scalar()
        assert credits_b is None
    with pg.app.connect() as conn:
        conn.execute(text("SELECT set_config('app.stripe_customer_id', 'cus_b', true)"))
        found = conn.execute(text("SELECT tenant_id, plan_status FROM tenant_billing")).all()
        assert found == [("tenant-b", "pro")]
        conn.execute(
            text(
                "UPDATE tenant_billing SET plan_status = 'past_due' "
                "WHERE stripe_customer_id = 'cus_b'"
            )
        )
        status = conn.execute(
            text("SELECT plan_status FROM tenant_billing WHERE stripe_customer_id = 'cus_b'")
        ).scalar_one()
        assert status == "past_due"
