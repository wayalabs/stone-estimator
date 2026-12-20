"""Tenant-scoped repository. The only sanctioned way to read or write tenant data.

Every query is filtered by the repository's tenant_id; there is no method that takes a
different tenant. On Postgres, row-level security is the second layer: the session must
already be bound to this tenant (see bind_tenant / get_db).
"""

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from stone_estimator.db.models import ApiKeyRow, CustomerRow, QuoteRow, Tenant
from stone_estimator.pipeline.models import Customer, JobType, Quote


class NotFound(LookupError):
    pass


def create_tenant(session: Session, tenant_id: str, name: str) -> Tenant:
    tenant = Tenant(id=tenant_id, name=name)
    session.add(tenant)
    session.flush()
    return tenant


class TenantRepository:
    def __init__(self, session: Session, tenant_id: str) -> None:
        if not tenant_id:
            raise ValueError("tenant_id is required")
        bound = session.info.get("tenant_id")
        if bound is not None and bound != tenant_id:
            raise PermissionError("session is bound to a different tenant")
        self.session = session
        self.tenant_id = tenant_id

    # Customers
    def add_customer(self, customer: Customer) -> CustomerRow:
        row = CustomerRow(
            tenant_id=self.tenant_id,
            name=customer.name,
            company=customer.company,
            email=customer.email,
            phone=customer.phone,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def get_customer(self, customer_id: int) -> CustomerRow:
        row = self.session.scalar(
            select(CustomerRow).where(
                CustomerRow.tenant_id == self.tenant_id, CustomerRow.id == customer_id
            )
        )
        if row is None:
            raise NotFound(f"customer {customer_id}")
        return row

    def list_customers(self) -> list[CustomerRow]:
        return list(
            self.session.scalars(
                select(CustomerRow)
                .where(CustomerRow.tenant_id == self.tenant_id)
                .order_by(CustomerRow.id)
            )
        )

    # Quotes
    def add_quote(self, quote: Quote, customer_id: int | None = None) -> QuoteRow:
        if quote.tenant_id != self.tenant_id:
            raise PermissionError("quote belongs to a different tenant")
        if customer_id is not None:
            self.get_customer(customer_id)  # raises NotFound for another tenant's customer
        row = QuoteRow(
            tenant_id=self.tenant_id,
            customer_id=customer_id,
            quote_number=quote.quote_number,
            status="approved" if quote.approved else "draft",
            job_type=quote.request.job_type.value,
            total_cents=quote.total_cents,
            price_list_id=quote.price_list_id,
            snapshot=quote.model_dump(mode="json"),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def get_quote(self, quote_id: int) -> QuoteRow:
        row = self.session.scalar(
            select(QuoteRow).where(QuoteRow.tenant_id == self.tenant_id, QuoteRow.id == quote_id)
        )
        if row is None:
            raise NotFound(f"quote {quote_id}")
        return row

    def list_quotes(self, job_type: JobType | None = None) -> list[QuoteRow]:
        query = select(QuoteRow).where(QuoteRow.tenant_id == self.tenant_id)
        if job_type is not None:
            query = query.where(QuoteRow.job_type == job_type.value)
        return list(self.session.scalars(query.order_by(QuoteRow.id)))

    def get_api_key(self, key_id: int) -> ApiKeyRow:
        row = self.session.scalar(
            select(ApiKeyRow).where(ApiKeyRow.tenant_id == self.tenant_id, ApiKeyRow.id == key_id)
        )
        if row is None:
            raise NotFound(f"api key {key_id}")
        return row

    def mark_approved(self, quote_id: int, api_key_id: int | None) -> QuoteRow:
        """Record approval on the row and on the frozen snapshot.

        The priced snapshot is not recomputed. The status change is a conditional
        update, and Postgres locks the row, so a second approval cannot replace
        the first approver or timestamp. ``api_key_id`` is null when a signed-in
        shop user approves the quote.
        """
        approved_by: int | None = None
        if api_key_id is not None:
            key = self.get_api_key(api_key_id)
            if key.revoked_at is not None:
                raise PermissionError("api key is revoked")
            approved_by = key.id
        stmt = select(QuoteRow).where(QuoteRow.tenant_id == self.tenant_id, QuoteRow.id == quote_id)
        if self.session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        row = self.session.scalar(stmt)
        if row is None:
            raise NotFound(f"quote {quote_id}")
        if row.status == "approved":
            return row
        quote = Quote.model_validate(row.snapshot).model_copy(update={"approved": True})
        approved_at = datetime.now(UTC)
        self.session.execute(
            update(QuoteRow)
            .where(
                QuoteRow.tenant_id == self.tenant_id,
                QuoteRow.id == quote_id,
                QuoteRow.status != "approved",
            )
            .values(
                status="approved",
                approved_at=approved_at,
                approved_by_key_id=approved_by,
                snapshot=quote.model_dump(mode="json"),
            )
        )
        self.session.flush()
        self.session.expire(row)
        # A concurrent approval matches zero rows. The re-read is that approval.
        return self.get_quote(quote_id)
