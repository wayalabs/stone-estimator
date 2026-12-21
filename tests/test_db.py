from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from stone_estimator.db import (
    Base,
    CustomerRow,
    QuoteRow,
    TenantRepository,
    bind_tenant,
    create_tenant,
    make_engine,
    make_session_factory,
    open_tenant_session,
)
from stone_estimator.db.repository import NotFound
from stone_estimator.keys import issue_api_key
from stone_estimator.pipeline.models import Customer
from stone_estimator.pipeline.pricebook import PriceBook
from stone_estimator.pipeline.pricing import price_quote
from stone_estimator.pipeline.tax import TaxTable
from tests.conftest import REPO_ROOT, make_request


@pytest.fixture
def session():
    engine = make_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with make_session_factory(engine)() as s:
        create_tenant(s, "tenant-a", "Tenant A")
        create_tenant(s, "tenant-b", "Tenant B")
        yield s


def _quote(tenant_id: str, book: PriceBook, tax_table: TaxTable):
    book = book.model_copy(update={"tenant_id": tenant_id})
    return price_quote(make_request(tenant_id=tenant_id), book, tax_table)


def test_tenant_a_cannot_read_tenant_b(session, example_book, tax_table) -> None:
    a, b = TenantRepository(session, "tenant-a"), TenantRepository(session, "tenant-b")
    cust_b = b.add_customer(Customer(name="B customer"))
    quote_b = b.add_quote(_quote("tenant-b", example_book, tax_table), customer_id=cust_b.id)
    a.add_customer(Customer(name="A customer"))

    assert [c.name for c in a.list_customers()] == ["A customer"]
    assert a.list_quotes() == []
    with pytest.raises(NotFound):
        a.get_customer(cust_b.id)
    with pytest.raises(NotFound):
        a.get_quote(quote_b.id)
    assert b.get_quote(quote_b.id).total_cents == quote_b.total_cents


def test_cannot_write_quote_for_another_tenant(session, example_book, tax_table) -> None:
    a = TenantRepository(session, "tenant-a")
    with pytest.raises(PermissionError):
        a.add_quote(_quote("tenant-b", example_book, tax_table))


def test_cannot_link_another_tenants_customer(session, example_book, tax_table) -> None:
    a, b = TenantRepository(session, "tenant-a"), TenantRepository(session, "tenant-b")
    cust_b = b.add_customer(Customer(name="B customer"))
    with pytest.raises(NotFound):
        a.add_quote(_quote("tenant-a", example_book, tax_table), customer_id=cust_b.id)


def test_composite_fk_blocks_cross_tenant_link_at_db_level(session) -> None:
    b = TenantRepository(session, "tenant-b")
    cust_b = b.add_customer(Customer(name="B customer"))
    session.add(QuoteRow(tenant_id="tenant-a", customer_id=cust_b.id, total_cents=1, snapshot={}))
    with pytest.raises(IntegrityError):
        session.flush()


def test_second_approve_keeps_the_first_approver(tmp_path: Path, example_book, tax_table) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'approve.db'}")
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    with open_tenant_session(factory, "tenant-a") as session:
        create_tenant(session, "tenant-a", "Tenant A")
        first, _raw = issue_api_key(session, "tenant-a", "first")
        second, _raw = issue_api_key(session, "tenant-a", "second")
        row = TenantRepository(session, "tenant-a").add_quote(
            _quote("tenant-a", example_book, tax_table)
        )
        quote_id, first_id, second_id = row.id, first.id, second.id

    stale = factory()
    bind_tenant(stale, "tenant-a")
    try:
        assert TenantRepository(stale, "tenant-a").get_quote(quote_id).status == "draft"
        with open_tenant_session(factory, "tenant-a") as winner:
            saved = TenantRepository(winner, "tenant-a").mark_approved(quote_id, first_id)
            assert saved.approved_by_key_id == first_id
            first_at = saved.approved_at
        kept = TenantRepository(stale, "tenant-a").mark_approved(quote_id, second_id)
        assert kept.approved_by_key_id == first_id
        assert kept.approved_at == first_at
        stale.commit()
    finally:
        stale.close()
        engine.dispose()


def test_snapshot_is_frozen_quote(session, example_book, tax_table) -> None:
    a = TenantRepository(session, "tenant-a")
    q = _quote("tenant-a", example_book, tax_table)
    row = a.add_quote(q)
    assert row.snapshot["total_cents"] == q.total_cents
    assert row.snapshot["tenant_id"] == "tenant-a"


def test_every_tenant_table_has_tenant_id() -> None:
    for table in Base.metadata.sorted_tables:
        if table.name not in {"tenants", "stripe_webhook_events"}:
            assert "tenant_id" in table.c, table.name
    assert CustomerRow.__table__.c.tenant_id.nullable is False


def test_alembic_upgrade_matches_models(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    upgraded = make_engine(url)
    tables = set(inspect(upgraded).get_table_names())
    assert {
        "tenants",
        "customers",
        "quotes",
        "api_keys",
        "supplier_catalogs",
        "shop_users",
        "password_reset_tokens",
        "tenant_billing",
        "stripe_webhook_events",
    } <= tables
    user_cols = {col["name"] for col in inspect(upgraded).get_columns("shop_users")}
    assert {"tenant_id", "email", "password_hash", "is_active", "created_at"} <= user_cols
    reset_cols = {col["name"] for col in inspect(upgraded).get_columns("password_reset_tokens")}
    assert {
        "tenant_id",
        "user_id",
        "token_hash",
        "expires_at",
        "used_at",
        "created_at",
    } <= reset_cols
    quote_cols = {col["name"] for col in inspect(upgraded).get_columns("quotes")}
    assert {"price_list_id", "approved_at", "approved_by_key_id"} <= quote_cols
    key_cols = {col["name"] for col in inspect(upgraded).get_columns("api_keys")}
    assert {"tenant_id", "key_hash", "key_prefix", "revoked_at"} <= key_cols
    billing_cols = {col["name"] for col in inspect(upgraded).get_columns("tenant_billing")}
    assert {
        "tenant_id",
        "plan_status",
        "quote_credits",
        "stripe_customer_id",
        "stripe_subscription_id",
        "current_period_end",
        "created_at",
        "updated_at",
    } <= billing_cols
    command.downgrade(cfg, "9f2c6b1e4a70")
    midway = set(inspect(make_engine(url)).get_table_names())
    assert "api_keys" not in midway
    assert {"tenants", "customers", "quotes"} <= midway
    command.downgrade(cfg, "base")
    assert set(inspect(make_engine(url)).get_table_names()) <= {"alembic_version"}
