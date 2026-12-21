"""ORM models. Money in integer cents. Tenant-scoped tables carry tenant_id.

Composite foreign keys (tenant_id, id) make it impossible to attach one tenant's quote
to another tenant's customer, even by mistake. Postgres row-level security is applied
by the Alembic migration, not by these classes.
"""

from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from stone_estimator.pipeline.models import JobType


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class CustomerRow(Base):
    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("tenant_id", "id", name="uq_customers_tenant_id_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    company: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class QuoteRow(Base):
    __tablename__ = "quotes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "quote_number", name="uq_quotes_tenant_number"),
        ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["customers.tenant_id", "customers.id"],
            name="fk_quotes_customer_same_tenant",
        ),
        CheckConstraint(
            "job_type IN (" + ", ".join(f"'{item.value}'" for item in JobType) + ")",
            name="ck_quotes_job_type",
        ),
        Index("ix_quotes_tenant_job_type", "tenant_id", "job_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    customer_id: Mapped[int | None] = mapped_column(Integer)
    quote_number: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="draft")
    job_type: Mapped[str] = mapped_column(
        String(32), default=JobType.COUNTERTOPS.value, server_default=JobType.COUNTERTOPS.value
    )
    total_cents: Mapped[int] = mapped_column(Integer)
    price_list_id: Mapped[str | None] = mapped_column(String(64))
    snapshot: Mapped[dict] = mapped_column(JSON, doc="Frozen priced Quote; never recomputed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by_key_id: Mapped[int | None] = mapped_column(Integer)


class SupplierCatalogRow(Base):
    """One imported supplier catalog for a tenant.

    ``payload`` is the parsed catalog, including supplier costs. It is read
    only by the estimator on the server. Do not put this column, or any field
    inside it, into HTML, JavaScript, or a customer-facing response.
    """

    __tablename__ = "supplier_catalogs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "catalog_id", name="uq_supplier_catalogs_tenant_catalog"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    catalog_id: Mapped[str] = mapped_column(String(128))
    supplier: Mapped[str] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    effective_on: Mapped[date] = mapped_column(Date)
    payload: Mapped[dict] = mapped_column(JSON)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TenantPricebookRow(Base):
    """A tenant's full price book, including the private cost-plus settings.

    ``payload`` is a validated ``PriceBook``. It is read only by the server. The
    cost-plus block inside it must never reach a customer-facing response.
    """

    __tablename__ = "tenant_pricebooks"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_tenant_pricebooks_tenant"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    payload: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TenantBrandFileRow(Base):
    """One file of a tenant's brand kit: ``branding.yaml`` or ``brand/<file>``.

    The layout mirrors the tenant folder, so the PDF renderer reads the same
    structure whether it came from disk or from here.
    """

    __tablename__ = "tenant_brand_files"
    __table_args__ = (UniqueConstraint("tenant_id", "path", name="uq_tenant_brand_files_path"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    path: Mapped[str] = mapped_column(String(200))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ShopUserRow(Base):
    """A shop login. The password is stored only as a scrypt hash.

    Email is normalized to lowercase and unique across tenants so a sign-in
    can find the account before the tenant session is bound. ``is_active``
    false keeps the row and refuses the session.
    """

    __tablename__ = "shop_users"
    __table_args__ = (
        UniqueConstraint("email", name="uq_shop_users_email"),
        UniqueConstraint("tenant_id", "id", name="uq_shop_users_tenant_id_id"),
        CheckConstraint("email = lower(email)", name="ck_shop_users_email_lower"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    email: Mapped[str] = mapped_column(String(320))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PasswordResetTokenRow(Base):
    """A one-time password reset. Only the SHA-256 hex digest of the token is stored.

    The plaintext token is emailed once and never written to the database or logs.
    ``used_at`` is set when the token is consumed or superseded. Lookup by hash
    happens before the tenant is known, matching the shop-user login email path.
    """

    __tablename__ = "password_reset_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_password_reset_tokens_token_hash"),
        UniqueConstraint("tenant_id", "id", name="uq_password_reset_tokens_tenant_id_id"),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["shop_users.tenant_id", "shop_users.id"],
            name="fk_password_reset_tokens_user_same_tenant",
            ondelete="CASCADE",
        ),
        Index("ix_password_reset_tokens_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("shop_users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TenantBillingRow(Base):
    """One billing row per tenant. Stripe ids are stored, never API secrets."""

    __tablename__ = "tenant_billing"
    __table_args__ = (
        CheckConstraint(
            "plan_status IN ('free', 'pro', 'grandfathered', 'past_due', 'canceled')",
            name="ck_tenant_billing_plan_status",
        ),
        CheckConstraint("quote_credits >= 0", name="ck_tenant_billing_quote_credits"),
        Index("ix_tenant_billing_stripe_customer_id", "stripe_customer_id"),
        Index("ix_tenant_billing_stripe_subscription_id", "stripe_subscription_id"),
    )

    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    plan_status: Mapped[str] = mapped_column(String(20), default="free")
    quote_credits: Mapped[int] = mapped_column(Integer, default=0)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(255))
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(255))
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class StripeWebhookEventRow(Base):
    """A processed Stripe event id. Duplicate deliveries must not apply twice."""

    __tablename__ = "stripe_webhook_events"

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(120))
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiKeyRow(Base):
    """A tenant API key. Only the sha256 of the full key is stored.

    The plaintext key is shown once, by the management CLI. ``key_prefix`` is the
    first characters of the secret, so an operator can tell keys apart.
    """

    __tablename__ = "api_keys"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_api_keys_tenant_id_id"),
        UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    key_hash: Mapped[str] = mapped_column(String(64))
    key_prefix: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def tenant_scoped_table_names() -> tuple[str, ...]:
    """Tables that carry tenant_id. The tenants registry is not one of them."""
    return tuple(table.name for table in Base.metadata.sorted_tables if "tenant_id" in table.c)
