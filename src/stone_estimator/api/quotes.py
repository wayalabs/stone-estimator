"""Quote lifecycle: save a priced quote, approve it, and render the PDF.

Every route requires a shop session cookie or ``X-API-Key``. The credential
selects the tenant; the session is bound to that tenant before any query.
The saved row keeps the price-list id and the confirmed inputs inside
``snapshot``, and the PDF is rendered from that snapshot. Branding is loaded
only when the PDF is rendered.
"""

import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, field_serializer

from stone_estimator.api.estimate import new_estimate_violation
from stone_estimator.billing import PaymentRequired, consume_quote_credit, require_quote_access
from stone_estimator.config import Settings, get_settings
from stone_estimator.db.deps import TenantContext, require_quote_auth
from stone_estimator.db.models import QuoteRow
from stone_estimator.db.repository import NotFound, TenantRepository
from stone_estimator.pipeline.models import JobType, Quote, QuoteRequest
from stone_estimator.pipeline.pricebook import PricingConfigError
from stone_estimator.pipeline.pricing import price_quote
from stone_estimator.pipeline.render import RenderError, render_quote_pdf
from stone_estimator.pipeline.review import blocks_approval, review_quote
from stone_estimator.pipeline.tax import TaxConfigError, load_tax_table
from stone_estimator.tenant_config import load_tenant_pricebook, tenant_brand

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["quotes"])

Auth = Annotated[TenantContext, Depends(require_quote_auth)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


class QuoteRecord(BaseModel):
    id: int
    tenant_id: str
    quote_number: str | None
    status: str
    job_type: JobType
    total_cents: int
    price_list_id: str | None
    created_at: datetime
    approved_at: datetime | None = None
    approved_by_key_id: int | None = None
    quote: Quote

    @field_serializer("created_at", "approved_at")
    def _utc(self, value: datetime | None) -> str | None:
        """SQLite returns naive timestamps. Always send UTC with an offset."""
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _record(row: QuoteRow) -> QuoteRecord:
    quote = Quote.model_validate(row.snapshot)
    return QuoteRecord(
        id=row.id,
        tenant_id=row.tenant_id,
        quote_number=row.quote_number,
        status=row.status,
        job_type=JobType(row.job_type),
        total_cents=row.total_cents,
        price_list_id=row.price_list_id or quote.price_list_id,
        created_at=row.created_at,
        approved_at=row.approved_at,
        approved_by_key_id=row.approved_by_key_id,
        quote=quote,
    )


def _load(ctx: TenantContext, quote_id: int) -> QuoteRow:
    try:
        return TenantRepository(ctx.session, ctx.tenant_id).get_quote(quote_id)
    except NotFound:
        raise HTTPException(status_code=404, detail="quote not found") from None


@router.post("/quotes", status_code=201, response_model=QuoteRecord)
def create_quote(body: QuoteRequest, ctx: Auth, settings: SettingsDep) -> QuoteRecord:
    """Price the same payload as ``POST /v1/estimate/check`` and store it as a draft."""
    if body.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=403, detail="tenant_id does not match the signed-in shop")
    try:
        require_quote_access(ctx.session, ctx.tenant_id)
    except PaymentRequired as exc:
        raise HTTPException(status_code=402, detail=str(exc)) from exc
    blocked = new_estimate_violation(body)
    if blocked is not None:
        raise HTTPException(status_code=422, detail=blocked)
    try:
        book = load_tenant_pricebook(settings, ctx.tenant_id, session=ctx.session)
    except PricingConfigError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        priced = price_quote(body, book, load_tax_table(settings.data_dir))
    except (PricingConfigError, TaxConfigError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    priced = priced.model_copy(update={"flags": review_quote(priced, book), "approved": False})
    repo = TenantRepository(ctx.session, ctx.tenant_id)
    customer = repo.add_customer(body.customer)
    row = repo.add_quote(priced, customer_id=customer.id)
    numbered = priced.model_copy(update={"quote_number": str(row.id)})
    row.quote_number = numbered.quote_number
    row.price_list_id = numbered.price_list_id
    row.snapshot = numbered.model_dump(mode="json")
    try:
        consume_quote_credit(ctx.session, ctx.tenant_id)
    except PaymentRequired as exc:
        raise HTTPException(status_code=402, detail=str(exc)) from exc
    ctx.session.flush()
    return _record(row)


@router.get("/quotes", response_model=list[QuoteRecord])
def list_quotes(
    ctx: Auth, job_type: Annotated[JobType | None, Query()] = None
) -> list[QuoteRecord]:
    """All of the tenant's quotes, or only one trade with ``?job_type=``."""
    repo = TenantRepository(ctx.session, ctx.tenant_id)
    return [_record(row) for row in repo.list_quotes(job_type)]


@router.get("/quotes/{quote_id}", response_model=QuoteRecord)
def get_quote(quote_id: int, ctx: Auth) -> QuoteRecord:
    return _record(_load(ctx, quote_id))


@router.post("/quotes/{quote_id}/approve", response_model=QuoteRecord)
def approve_quote(quote_id: int, ctx: Auth) -> QuoteRecord:
    row = _load(ctx, quote_id)
    if row.status != "approved":
        quote = Quote.model_validate(row.snapshot)
        if blocks_approval(quote.flags):
            raise HTTPException(status_code=409, detail="high-severity review flags block approval")
        row = TenantRepository(ctx.session, ctx.tenant_id).mark_approved(quote_id, ctx.api_key_id)
        if ctx.api_key_id is not None and row.approved_by_key_id == ctx.api_key_id:
            logger.info(
                "approved quote %s for tenant %s with api key %s",
                row.id,
                ctx.tenant_id,
                ctx.api_key_id,
            )
        elif ctx.user_id is not None:
            logger.info(
                "approved quote %s for tenant %s with shop user %s",
                row.id,
                ctx.tenant_id,
                ctx.user_id,
            )
    return _record(row)


@router.get("/quotes/{quote_id}/pdf")
def quote_pdf(quote_id: int, ctx: Auth, settings: SettingsDep, draft: bool = False) -> Response:
    """Render an approved quote. ``draft=true`` watermarks a quote that is not approved."""
    row = _load(ctx, quote_id)
    quote = Quote.model_validate(row.snapshot)
    if (row.status != "approved" or not quote.approved) and not draft:
        raise HTTPException(status_code=409, detail="quote is not approved")
    try:
        with tenant_brand(settings, ctx.tenant_id, session=ctx.session) as (brand, brand_dir):
            pdf = render_quote_pdf(
                quote,
                brand,
                allow_draft=not quote.approved,
                brand_dir=brand_dir,
            )
    except RenderError as exc:
        message = str(exc)
        status = 409 if "not approved" in message else 404
        raise HTTPException(status_code=status, detail=message) from exc
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="quote-{row.id}.pdf"'},
    )
