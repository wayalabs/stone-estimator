"""POST /v1/estimate/check: validate and price an estimate request without saving it.

This route does not save a quote. Without ``X-API-Key`` it is the public
customer estimate: rate pricing only, totals only, rate limited per client address.
With a key for the same tenant it also allows cost-plus pricing and returns the
internal build-up. The tenant comes from the request body and must have a price book
on disk. Supplier
catalogs are read from Postgres when that tenant has imported rows, and from
the data directory otherwise. Saving the result is ``POST /v1/quotes``, which
requires ``X-API-Key``.
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from stone_estimator.config import Settings, get_settings
from stone_estimator.db.deps import TenantContext, optional_api_key, raise_if_database_unavailable
from stone_estimator.pipeline.disclosure import (
    QUARTZ_DISCLOSURE_NOTE,
    QUARTZ_DISCLOSURE_REQUIRED,
    is_quartz_category,
    quartz_disclosure_missing,
)
from stone_estimator.pipeline.materials import (
    UNSUPPORTED_MATERIAL_MESSAGE,
    is_solid_surface_spec,
)
from stone_estimator.pipeline.models import (
    EstimateStage,
    LineItem,
    PaymentInstallment,
    PricingMode,
    Quote,
    QuoteRequest,
    ReviewFlag,
    TaxTreatment,
    TermsKind,
    resolve_stage,
)
from stone_estimator.pipeline.pricebook import PriceBook, PricingConfigError
from stone_estimator.pipeline.pricing import job_sq_ft, price_quote
from stone_estimator.pipeline.review import blocks_approval, review_quote
from stone_estimator.pipeline.tax import TaxConfigError, TaxTable, load_tax_table
from stone_estimator.ratelimit import enforce_public_rate_limit
from stone_estimator.stone.catalog import SupplierCatalog, scrub_supplier_text
from stone_estimator.stone.merge import BALLPARK_DISCLAIMER, SourceListDate
from stone_estimator.stone.needs_size import (
    cited_stone_needs_size,
    needs_size_review_flag,
)
from stone_estimator.tenant_config import load_tenant_pricebook

router = APIRouter(prefix="/v1/estimate", tags=["estimate"])


class TaxResult(BaseModel):
    treatment: TaxTreatment | None
    tax_cents: int
    note: str | None


class CardOption(BaseModel):
    fee_cents: int
    total_cents: int


class AlsoAvailablePublic(BaseModel):
    """Customer-facing alternate supplier listing. No unit costs."""

    supplier: str
    effective_date: date
    page_number: int | None = None
    list_name: str | None = None
    printed_name: str


class BudgetTierTotal(BaseModel):
    """Customer-facing good / better / best totals. No supplier unit costs."""

    tier: str
    supplier: str
    effective_date: date
    example_color: str | None = None
    color_no: str | None = None
    page_number: int | None = None
    list_name: str | None = None
    source_file: str | None = None
    also_available_from: list[AlsoAvailablePublic] = Field(default_factory=list)
    total_cents: int
    cash_or_zelle_total_cents: int
    # Customer sell rate for this option, dollars per sq ft in cents. Not a supplier cost.
    installed_rate_cents: int | None = None
    card_option: CardOption | None = None
    terms: TermsKind | None = None
    stale: bool = False
    flags: list[ReviewFlag] = Field(default_factory=list)


class BudgetOptionsPayload(BaseModel):
    is_ballpark: bool = True
    disclaimer: str = BALLPARK_DISCLAIMER
    source_list_dates: list[SourceListDate] = Field(default_factory=list)
    options: list[BudgetTierTotal] = Field(default_factory=list)


class CheckResponse(BaseModel):
    valid: bool
    errors: list[str] = Field(default_factory=list)
    tenant_id: str
    stage: EstimateStage
    price_list_id: str | None = None
    sq_ft: float | None = None
    material: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal_cents: int | None = None
    total_cents: int | None = None
    tax: TaxResult | None = None
    terms: TermsKind | None = None
    deposit_schedule: list[PaymentInstallment] = Field(default_factory=list)
    cash_or_zelle_total_cents: int | None = None
    card_option: CardOption | None = None
    budget_options: BudgetOptionsPayload | None = None
    internal_breakdown: list[LineItem] = Field(default_factory=list)
    warnings: list[ReviewFlag] = Field(default_factory=list)
    blocks_approval: bool = False
    disclosure: str | None = None


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    return scrub_supplier_text(value)


def _installed_rate_cents(quote: Quote) -> int | None:
    """Sell rate on the customer countertop line. Supplier unit cost is not used."""
    for line in quote.line_items:
        if line.shown_on_quote and line.kind == "material":
            return line.rate_cents
    return None


def _card_option(fee_cents: int | None, total_cents: int | None) -> CardOption | None:
    if fee_cents is None or total_cents is None:
        return None
    return CardOption(fee_cents=fee_cents, total_cents=total_cents)


def _empty_budget_payload() -> BudgetOptionsPayload:
    return BudgetOptionsPayload(
        is_ballpark=True,
        disclaimer=BALLPARK_DISCLAIMER,
        source_list_dates=[],
        options=[],
    )


def budget_payload_for_check(
    request: QuoteRequest,
    book: PriceBook,
    tax_table: TaxTable,
    catalogs: list[SupplierCatalog],
) -> BudgetOptionsPayload | None:
    """Ballpark good / better / best totals from supplier tiers, if any.

    Missing or inapplicable catalogs yield an empty payload. Supplier unit
    costs, cost-plus build-ups, and price spreads are omitted.
    """
    from stone_estimator.stone.budget import price_budget_options

    if not catalogs:
        return _empty_budget_payload()
    try:
        result = price_budget_options(request, book, tax_table, catalogs)
    except PricingConfigError:
        return _empty_budget_payload()
    options: list[BudgetTierTotal] = []
    for option in result.options:
        options.append(
            BudgetTierTotal(
                tier=option.tier.value,
                supplier=scrub_supplier_text(option.supplier),
                effective_date=option.effective_date,
                example_color=_clean(option.example_color),
                color_no=_clean(option.color_no),
                page_number=option.page_number,
                list_name=_clean(option.list_name),
                source_file=_clean(option.source_file),
                installed_rate_cents=_installed_rate_cents(option.quote),
                also_available_from=[
                    AlsoAvailablePublic(
                        supplier=scrub_supplier_text(alt.supplier),
                        effective_date=alt.effective_date,
                        page_number=alt.page_number,
                        list_name=_clean(alt.list_name),
                        printed_name=scrub_supplier_text(alt.printed_name),
                    )
                    for alt in option.also_available_from
                ],
                total_cents=option.quote.total_cents,
                cash_or_zelle_total_cents=option.quote.total_cents,
                card_option=_card_option(
                    option.quote.card_fee_cents, option.quote.card_total_cents
                ),
                terms=option.quote.terms_kind,
                stale=option.stale,
                flags=list(option.flags),
            )
        )
    return BudgetOptionsPayload(
        is_ballpark=result.is_ballpark,
        disclaimer=result.disclaimer,
        source_list_dates=result.source_list_dates,
        options=options,
    )


def _from_quote(
    quote: Quote,
    *,
    stage: EstimateStage,
    budget: BudgetOptionsPayload | None,
    warnings: list[ReviewFlag],
) -> CheckResponse:
    return CheckResponse(
        valid=True,
        tenant_id=quote.tenant_id,
        stage=stage,
        price_list_id=quote.price_list_id,
        sq_ft=quote.sq_ft,
        material=quote.material_name,
        line_items=quote.line_items,
        subtotal_cents=quote.subtotal_cents,
        total_cents=quote.total_cents,
        tax=TaxResult(
            treatment=quote.tax_treatment, tax_cents=quote.tax_cents, note=quote.tax_note
        ),
        terms=quote.terms_kind,
        deposit_schedule=quote.payment_schedule,
        cash_or_zelle_total_cents=quote.total_cents,
        card_option=_card_option(quote.card_fee_cents, quote.card_total_cents),
        budget_options=budget,
        internal_breakdown=quote.internal_breakdown,
        warnings=warnings,
        blocks_approval=blocks_approval(warnings),
        disclosure=QUARTZ_DISCLOSURE_NOTE
        if is_quartz_category(quote.request.material_category)
        else None,
    )


PUBLIC_COST_PLUS_DETAIL = (
    "cost-plus pricing and supplier cost inputs need an API key for this tenant"
)


def new_estimate_violation(request: QuoteRequest) -> str | None:
    """Why a new estimate or quote must be rejected, or None."""
    if is_solid_surface_spec(request.material_name, request.specified_material):
        return UNSUPPORTED_MATERIAL_MESSAGE
    if quartz_disclosure_missing(request):
        return QUARTZ_DISCLOSURE_REQUIRED
    return None


def public_input_violation(request: QuoteRequest) -> str | None:
    """Why an anonymous caller may not send this request, or None.

    Anonymous callers price at a sell rate only. Cost-plus runs the tenant's private
    markup and labor rates against a supplier cost the caller provides, and that is a
    shop tool, not a customer one.
    """
    if (
        request.pricing_mode is not PricingMode.RATE
        or request.slab_unit_cost_cents is not None
        or request.supplier_tax_bps != 0
    ):
        return PUBLIC_COST_PLUS_DETAIL
    return None


def optional_keyed_context(
    ctx: Annotated[TenantContext | None, Depends(optional_api_key)],
) -> TenantContext | None:
    return ctx


@router.post("/check", response_model=CheckResponse)
def check_estimate(
    request: QuoteRequest,
    http_request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    ctx: Annotated[TenantContext | None, Depends(optional_keyed_context)],
) -> Response:
    """Price an estimate. Anonymous callers get customer-facing totals only.

    With a valid ``X-API-Key`` for the same tenant the response also carries
    ``internal_breakdown`` (the internal cost build-up) and cost-plus pricing is
    allowed. Without a key the ``internal_breakdown`` key is absent from the JSON.
    """
    if ctx is None:
        enforce_public_rate_limit(http_request, settings)
        problem = public_input_violation(request)
        if problem is not None:
            raise HTTPException(status_code=403, detail=problem)
    elif request.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=403, detail="tenant_id does not match the API key")
    blocked = new_estimate_violation(request)
    if blocked is not None:
        raise HTTPException(status_code=422, detail=blocked)
    result = run_estimate_check(request, settings, keyed=ctx is not None)
    if ctx is None:
        return JSONResponse(result.model_dump(mode="json", exclude={"internal_breakdown"}))
    return JSONResponse(result.model_dump(mode="json"))


def run_estimate_check(request: QuoteRequest, settings: Settings, *, keyed: bool) -> CheckResponse:
    """Price a request. The internal build-up is returned only when ``keyed``."""
    blocked = new_estimate_violation(request)
    if blocked is not None:
        raise HTTPException(status_code=422, detail=blocked)
    response = _price_check(request, settings)
    if keyed or not response.internal_breakdown:
        return response
    return response.model_copy(update={"internal_breakdown": []})


def _price_check(request: QuoteRequest, settings: Settings) -> CheckResponse:
    stage = resolve_stage(request)
    try:
        book = load_tenant_pricebook(settings, request.tenant_id)
    except PricingConfigError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise_if_database_unavailable(exc)
        raise

    try:
        tax_table = load_tax_table(settings.data_dir)
    except TaxConfigError as exc:
        return CheckResponse(
            valid=False, errors=[str(exc)], tenant_id=request.tenant_id, stage=stage
        )

    warnings: list[ReviewFlag] = []
    if stage is EstimateStage.PRELIMINARY:
        warnings.append(
            ReviewFlag(
                code="preliminary_estimate",
                severity="low",
                message="Ballpark estimate before a drawing or measured takeoff.",
            )
        )

    quote: Quote | None = None
    try:
        quote = price_quote(request, book, tax_table)
    except (PricingConfigError, TaxConfigError) as exc:
        # Preliminary estimates may omit a price-book rate and still return
        # ballpark budget options. Other pricing errors stay hard failures.
        soft = stage is EstimateStage.PRELIMINARY and "rate mode needs rate_cents_per_sq_ft" in str(
            exc
        )
        if not soft:
            return CheckResponse(
                valid=False, errors=[str(exc)], tenant_id=request.tenant_id, stage=stage
            )
        warnings.append(
            ReviewFlag(
                code="no_firm_total",
                severity="low",
                message=str(exc),
            )
        )

    budget: BudgetOptionsPayload | None
    try:
        area = job_sq_ft(request)
    except PricingConfigError as exc:
        return CheckResponse(
            valid=False, errors=[str(exc)], tenant_id=request.tenant_id, stage=stage
        )
    from stone_estimator.stone.catalog_store import load_estimate_catalogs

    catalogs = load_estimate_catalogs(settings.data_dir, request.tenant_id)
    budget = budget_payload_for_check(request, book, tax_table, catalogs)
    if stage is EstimateStage.FINAL and (budget is None or not budget.options):
        budget = None
    elif stage is EstimateStage.PRELIMINARY and budget is None:
        budget = _empty_budget_payload()
    option_names: list[str] = []
    if budget is not None:
        for option in budget.options:
            if option.example_color:
                option_names.append(option.example_color)
            option_names.extend(alt.printed_name for alt in option.also_available_from)
    if cited_stone_needs_size(request, catalogs, option_names=option_names):
        flag = needs_size_review_flag()
        if flag.code not in {f.code for f in warnings}:
            warnings.append(flag)

    if quote is None:
        return CheckResponse(
            valid=True,
            tenant_id=request.tenant_id,
            stage=stage,
            sq_ft=float(area),
            budget_options=budget,
            warnings=warnings,
            blocks_approval=blocks_approval(warnings),
        )

    warnings = list(review_quote(quote, book)) + warnings
    return _from_quote(quote, stage=stage, budget=budget, warnings=warnings)
