"""password reset tokens

Revision ID: c9e4a1b70d28
Revises: a8c4e2b91d70
Create Date: 2026-12-21 15:00:00.000000

Adds hashed, single-use password reset tokens. SQLite upgrades create the
table and stop. Postgres also grants the non-owner app role and forces
row-level security. A second SELECT policy lets a reset look up a row by
token hash before ``app.tenant_id`` is bound; writes still require the
tenant setting.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from stone_estimator.config import get_settings
from stone_estimator.sql_ident import require_ident

revision: str = "c9e4a1b70d28"
down_revision: str | Sequence[str] | None = "a8c4e2b91d70"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POLICY = "tenant_isolation"
LOOKUP_POLICY = "reset_lookup"
TABLE = "password_reset_tokens"


def upgrade() -> None:
    """Create hashed password-reset tokens."""
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["shop_users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["shop_users.tenant_id", "shop_users.id"],
            name="fk_password_reset_tokens_user_same_tenant",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_password_reset_tokens_token_hash"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_password_reset_tokens_tenant_id_id"),
    )
    op.create_index("ix_password_reset_tokens_tenant_id", TABLE, ["tenant_id"], unique=False)
    op.create_index("ix_password_reset_tokens_user_id", TABLE, ["user_id"], unique=False)

    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    role = require_ident(get_settings().app_db_role)
    table = require_ident(TABLE)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {role}")
    op.execute(f"GRANT USAGE, SELECT ON SEQUENCE {require_ident(TABLE + '_id_seq')} TO {role}")
    _enable_tenant_policy(table, role)
    op.execute(
        f"CREATE POLICY {LOOKUP_POLICY} ON {table} "
        f"AS PERMISSIVE FOR SELECT TO {role} "
        "USING (token_hash = current_setting('app.reset_token_hash', true))"
    )


def downgrade() -> None:
    """Drop hashed password-reset tokens."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        role = require_ident(get_settings().app_db_role)
        table = require_ident(TABLE)
        op.execute(f"DROP POLICY IF EXISTS {LOOKUP_POLICY} ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        sequence = require_ident(TABLE + "_id_seq")
        op.execute(f"REVOKE ALL ON SEQUENCE {sequence} FROM {role}")
        op.execute(f"REVOKE ALL ON TABLE {table} FROM {role}")
    op.drop_index("ix_password_reset_tokens_user_id", table_name=TABLE)
    op.drop_index("ix_password_reset_tokens_tenant_id", table_name=TABLE)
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
