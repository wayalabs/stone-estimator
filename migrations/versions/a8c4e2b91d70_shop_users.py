"""shop users

Revision ID: a8c4e2b91d70
Revises: f3c8a1d27b90
Create Date: 2026-12-20 15:10:00.000000

Adds shop login accounts. SQLite upgrades create the table and stop. Postgres
also grants the non-owner app role and forces row-level security. A second
SELECT policy lets sign-in find a row by email before ``app.tenant_id`` is
bound; writes still require the tenant setting.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from stone_estimator.config import get_settings
from stone_estimator.sql_ident import require_ident

revision: str = "a8c4e2b91d70"
down_revision: str | Sequence[str] | None = "f3c8a1d27b90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY = "tenant_isolation"
LOGIN_POLICY = "login_lookup"
TABLE = "shop_users"


def upgrade() -> None:
    """Create shop user accounts."""
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email", name="uq_shop_users_email"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_shop_users_tenant_id_id"),
        sa.CheckConstraint("email = lower(email)", name="ck_shop_users_email_lower"),
    )
    op.create_index("ix_shop_users_tenant_id", TABLE, ["tenant_id"], unique=False)

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    role = require_ident(get_settings().app_db_role)
    table = require_ident(TABLE)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {role}")
    op.execute(f"GRANT USAGE, SELECT ON SEQUENCE {require_ident(TABLE + '_id_seq')} TO {role}")
    _enable_tenant_policy(table, role)
    op.execute(
        f"CREATE POLICY {LOGIN_POLICY} ON {table} "
        f"AS PERMISSIVE FOR SELECT TO {role} "
        "USING (email = current_setting('app.login_email', true))"
    )


def downgrade() -> None:
    """Drop shop user accounts."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        role = require_ident(get_settings().app_db_role)
        table = require_ident(TABLE)
        op.execute(f"DROP POLICY IF EXISTS {LOGIN_POLICY} ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        sequence = require_ident(TABLE + "_id_seq")
        op.execute(f"REVOKE ALL ON SEQUENCE {sequence} FROM {role}")
        op.execute(f"REVOKE ALL ON TABLE {table} FROM {role}")
    op.drop_index("ix_shop_users_tenant_id", table_name=TABLE)
    op.drop_table(TABLE)


def _enable_tenant_policy(table: str, role: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {POLICY} ON {table} "
        f"AS PERMISSIVE FOR ALL TO {role} "
        "USING (tenant_id = current_setting('app.tenant_id', true)) "
        "WITH CHECK (tenant_id = current_setting('app.tenant_id', true))"
    )
