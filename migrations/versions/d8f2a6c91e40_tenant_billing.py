"""tenant billing and stripe webhook events

Revision ID: d8f2a6c91e40
Revises: c9e4a1b70d28
Create Date: 2026-12-21 16:00:00.000000

Adds per-tenant billing state and a Stripe webhook idempotency table.
SQLite upgrades create the tables, backfill tenant t001 as grandfathered
when that tenant exists, and stop. Postgres also grants the non-owner app
role and forces row-level security on tenant_billing. A second SELECT and
UPDATE policy lets a verified webhook find a row by Stripe customer or
subscription id before ``app.tenant_id`` is bound.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from stone_estimator.config import get_settings
from stone_estimator.sql_ident import require_ident

revision: str = "d8f2a6c91e40"
down_revision: str | Sequence[str] | None = "c9e4a1b70d28"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY = "tenant_isolation"
LOOKUP_POLICY = "webhook_lookup"
UPDATE_POLICY = "webhook_update"
BILLING = "tenant_billing"
EVENTS = "stripe_webhook_events"
PLAN_STATUSES = ("free", "pro", "grandfathered", "past_due", "canceled")


def upgrade() -> None:
    """Create billing rows, webhook idempotency, and grandfather t001."""
    op.create_table(
        BILLING,
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("plan_status", sa.String(length=20), nullable=False),
        sa.Column("quote_credits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stripe_customer_id", sa.String(length=255), nullable=True),
        sa.Column("stripe_subscription_id", sa.String(length=255), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("tenant_id"),
        sa.CheckConstraint(
            "plan_status IN (" + ", ".join(f"'{status}'" for status in PLAN_STATUSES) + ")",
            name="ck_tenant_billing_plan_status",
        ),
        sa.CheckConstraint("quote_credits >= 0", name="ck_tenant_billing_quote_credits"),
    )
    op.create_index(
        "ix_tenant_billing_stripe_customer_id",
        BILLING,
        ["stripe_customer_id"],
        unique=False,
    )
    op.create_index(
        "ix_tenant_billing_stripe_subscription_id",
        BILLING,
        ["stripe_subscription_id"],
        unique=False,
    )
    op.create_table(
        EVENTS,
        sa.Column("event_id", sa.String(length=255), nullable=False),
        sa.Column("event_type", sa.String(length=120), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("event_id"),
    )
    _backfill_grandfathered()

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    role = require_ident(get_settings().app_db_role)
    billing = require_ident(BILLING)
    events = require_ident(EVENTS)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {billing} TO {role}")
    op.execute(f"GRANT SELECT, INSERT ON TABLE {events} TO {role}")
    _enable_tenant_policy(billing, role)
    op.execute(
        f"CREATE POLICY {LOOKUP_POLICY} ON {billing} "
        f"AS PERMISSIVE FOR SELECT TO {role} "
        "USING ("
        "stripe_customer_id = current_setting('app.stripe_customer_id', true) "
        "OR stripe_subscription_id = current_setting('app.stripe_subscription_id', true)"
        ")"
    )
    op.execute(
        f"CREATE POLICY {UPDATE_POLICY} ON {billing} "
        f"AS PERMISSIVE FOR UPDATE TO {role} "
        "USING ("
        "stripe_customer_id = current_setting('app.stripe_customer_id', true) "
        "OR stripe_subscription_id = current_setting('app.stripe_subscription_id', true)"
        ") "
        "WITH CHECK ("
        "stripe_customer_id = current_setting('app.stripe_customer_id', true) "
        "OR stripe_subscription_id = current_setting('app.stripe_subscription_id', true)"
        ")"
    )


def downgrade() -> None:
    """Drop billing rows and webhook idempotency."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        role = require_ident(get_settings().app_db_role)
        billing = require_ident(BILLING)
        events = require_ident(EVENTS)
        op.execute(f"DROP POLICY IF EXISTS {UPDATE_POLICY} ON {billing}")
        op.execute(f"DROP POLICY IF EXISTS {LOOKUP_POLICY} ON {billing}")
        op.execute(f"DROP POLICY IF EXISTS {POLICY} ON {billing}")
        op.execute(f"ALTER TABLE {billing} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {billing} DISABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON TABLE {billing} FROM {role}")
        op.execute(f"REVOKE ALL ON TABLE {events} FROM {role}")
    op.drop_table(EVENTS)
    op.drop_index("ix_tenant_billing_stripe_subscription_id", table_name=BILLING)
    op.drop_index("ix_tenant_billing_stripe_customer_id", table_name=BILLING)
    op.drop_table(BILLING)


def _backfill_grandfathered() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
            """
            INSERT OR IGNORE INTO tenant_billing (
                tenant_id, plan_status, quote_credits, created_at, updated_at
            )
            SELECT id, 'grandfathered', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            FROM tenants
            WHERE id = 't001'
            """
        )
        return
    op.execute(
        """
        INSERT INTO tenant_billing (
            tenant_id, plan_status, quote_credits, created_at, updated_at
        )
        SELECT id, 'grandfathered', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
        FROM tenants
        WHERE id = 't001'
        ON CONFLICT (tenant_id) DO NOTHING
        """
    )


def _enable_tenant_policy(table: str, role: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {POLICY} ON {table} "
        f"AS PERMISSIVE FOR ALL TO {role} "
        "USING (tenant_id = current_setting('app.tenant_id', true)) "
        "WITH CHECK (tenant_id = current_setting('app.tenant_id', true))"
    )
