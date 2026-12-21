"""Stage 2: pricing. Deterministic, pure, integer cents. No AI.

Two modes, both driven entirely by the tenant's price book:

- ``rate``: price per sq ft chosen by the estimator, checked against the material's band.
- ``cost_plus``: slab cost (tax paid to the supplier included) + tenant markup + per-sq-ft
  labor, with a tiered minimum-profit floor. The build-up goes to ``internal_breakdown``
  only; the customer sees one countertop line.

Order: material/labor -> add-ons -> custom items -> tenant overrides -> subtotal -> tax ->
total -> payment schedule -> card option.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from stone_estimator.pipeline.materials import UnsupportedMaterialError, resolve_material
from stone_estimator.pipeline.models import (
    CustomerType,
    LineItem,
    PricingMode,
    PropertyUse,
    Quote,
    QuoteRequest,
    ReviewFlag,
)
from stone_estimator.pipeline.pricebook import PriceBook, PriceList, PricingConfigError
from stone_estimator.pipeline.tax import (
    TaxConfigError,
    TaxTable,
    decide_treatment,
)
from stone_estimator.pipeline.terms import (
    TEMPLATES,
    payment_schedule,
    select_terms_for_job,
    terms_flags_for_job,
)

BPS = Decimal(10_000)
RESIDENTIAL_DEPOSIT_CAP_TOTAL_CENTS = 2_500_000  # ORC 4722: residential contracts over $25,000
RESIDENTIAL_DEPOSIT_CAP_BPS = 1_000  # 10% (75% allowed on special-order items)
VISA_SURCHARGE_CAP_BPS = 300  # Visa caps credit-card surcharges at 3%; no debit surcharges


def round_cents(value: Decimal) -> int:
    """Round half up to a whole cent."""
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def apply_bps(amount_cents: int, bps: int) -> int:
    return round_cents(Decimal(amount_cents) * Decimal(bps) / BPS)


def piece_area_sq_ft(length_in: float, depth_in: float) -> Decimal:
    """Exact area in square feet. The job total is rounded once, not per piece."""
    return Decimal(str(length_in)) * Decimal(str(depth_in)) / Decimal(144)


def round_sq_ft(area: Decimal) -> int:
    """Nearest whole square foot. .5 and above rounds up. Not banker's rounding."""
    return int(area.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def piece_sq_ft(length_in: float, depth_in: float) -> int:
    """One piece rounded half up. A multi-piece job uses ``round_sq_ft`` on the sum."""
    return round_sq_ft(piece_area_sq_ft(length_in, depth_in))


def job_sq_ft(request: QuoteRequest) -> Decimal:
    """Whole square feet used for price and deposit rules.

    Piece areas are summed, then rounded once. An override or approximate
    square footage is rounded the same way, so 70.4 and a piece total of
    70.4 both count as 70.
    """
    if request.sq_ft_override is not None:
        return Decimal(round_sq_ft(Decimal(str(request.sq_ft_override))))
    if request.pieces:
        total = sum(
            (piece_area_sq_ft(p.length_in, p.depth_in) for p in request.pieces),
            Decimal(0),
        )
        return Decimal(round_sq_ft(total))
    if request.approx_sq_ft is not None:
        return Decimal(round_sq_ft(Decimal(str(request.approx_sq_ft))))
    if request.approx_linear_ft is not None and request.approx_depth_in is not None:
        exact = (
            Decimal(str(request.approx_linear_ft))
            * Decimal(str(request.approx_depth_in))
            / Decimal(12)
        )
        return Decimal(round_sq_ft(exact))
    raise PricingConfigError(
        "no pieces, no sq_ft_override, and no approximate size: square footage unknown"
    )


def _area_sq_ft(request: QuoteRequest, area: str) -> Decimal | None:
    if not request.pieces:
        return None
    needle = area.lower()
    total = sum(
        (
            piece_area_sq_ft(p.length_in, p.depth_in)
            for p in request.pieces
            if needle in p.area.lower()
        ),
        Decimal(0),
    )
    return Decimal(round_sq_ft(total))


def _fmt_sq_ft(sq_ft: Decimal) -> float:
    return float(sq_ft.normalize()) if sq_ft != sq_ft.to_integral() else float(int(sq_ft))


def _countertop_line(description: str, sq_ft: Decimal, amount: int, rate: int) -> LineItem:
    return LineItem(
        kind="material",
        description=description,
        qty=_fmt_sq_ft(sq_ft),
        unit="sq ft",
        rate_cents=rate,
        amount_cents=amount,
    )


def _price_rate_mode(
    request: QuoteRequest, price_list: PriceList, sq_ft: Decimal, material: str
) -> tuple[list[LineItem], list[ReviewFlag]]:
    flags: list[ReviewFlag] = []
    rate = request.rate_cents_per_sq_ft
    if rate is None:
        raise PricingConfigError("rate mode needs rate_cents_per_sq_ft")
    band = price_list.material_band(request.material_category)
    if band is None or band.min_cents_per_sq_ft is None or band.max_cents_per_sq_ft is None:
        flags.append(
            ReviewFlag(
                code="price_band_missing",
                severity="medium",
                message=f"No price band on file for {request.material_category.value}; "
                "rate not checked.",
            )
        )
    elif not band.min_cents_per_sq_ft <= rate <= band.max_cents_per_sq_ft:
        flags.append(
            ReviewFlag(
                code="rate_outside_band",
                severity="medium",
                message=f"Rate {rate / 100:.2f}/sq ft is outside the "
                f"{request.material_category.value} band "
                f"{band.min_cents_per_sq_ft / 100:.2f}-{band.max_cents_per_sq_ft / 100:.2f}.",
            )
        )
    amount = round_cents(sq_ft * rate)
    line = _countertop_line(
        f"{material} countertops, {request.thickness}, fabricated and installed",
        sq_ft,
        amount,
        rate,
    )
    return [line], flags


def _price_cost_plus(
    request: QuoteRequest, book: PriceBook, sq_ft: Decimal, material: str
) -> tuple[list[LineItem], list[LineItem]]:
    cfg = book.cost_plus
    if cfg is None:
        raise PricingConfigError("tenant has no cost_plus config")
    if request.slab_count is None or request.slab_unit_cost_cents is None:
        raise PricingConfigError("cost_plus mode needs slab_count and slab_unit_cost_cents")

    slab_pre_tax = request.slab_unit_cost_cents * request.slab_count
    slab_tax_in = round_cents(Decimal(slab_pre_tax) * (BPS + request.supplier_tax_bps) / BPS)
    markup = apply_bps(slab_tax_in, cfg.slab_markup_bps)
    fab_install = round_cents(sq_ft * cfg.fab_install_cents_per_sq_ft)
    fabricator = round_cents(sq_ft * cfg.fabricator_installer_cents_per_sq_ft)
    profit = markup + fab_install + fabricator
    floor = (
        cfg.min_profit_small_job_cents
        if sq_ft <= Decimal(str(cfg.small_job_max_sq_ft))
        else cfg.min_profit_cents
    )
    adjustment = max(0, floor - profit)
    qty = _fmt_sq_ft(sq_ft)

    def internal(kind: str, desc: str, q: float, unit: str, rate: int, amt: int) -> LineItem:
        return LineItem(
            kind=kind,
            description=desc,
            qty=q,
            unit=unit,
            rate_cents=rate,
            amount_cents=amt,
            shown_on_quote=False,
        )

    breakdown = [
        internal(
            "material",
            "Slab cost incl. supplier tax",
            request.slab_count,
            "slab",
            request.slab_unit_cost_cents,
            slab_tax_in,
        ),
        internal("adjustment", "Handling", 1, "lot", markup, markup),
        internal(
            "labor",
            "Fabrication and installation",
            qty,
            "sq ft",
            cfg.fab_install_cents_per_sq_ft,
            fab_install,
        ),
        internal(
            "labor",
            "Fabricator and installer",
            qty,
            "sq ft",
            cfg.fabricator_installer_cents_per_sq_ft,
            fabricator,
        ),
    ]
    if adjustment:
        breakdown.append(
            internal("adjustment", "Minimum job adjustment", 1, "lot", adjustment, adjustment)
        )
    amount = slab_tax_in + markup + fab_install + fabricator + adjustment
    blended = round_cents(Decimal(amount) / sq_ft)
    line = _countertop_line(
        f"{material} countertops, {request.thickness}, fabricated and installed",
        sq_ft,
        amount,
        blended,
    )
    return [line], breakdown


def _addon_lines(request: QuoteRequest, price_list: PriceList) -> list[LineItem]:
    lines: list[LineItem] = []
    for code, qty in request.addons.items():
        if qty <= 0:
            continue
        addon = price_list.addons.get(code)
        if addon is None:
            raise PricingConfigError(f"unknown add-on {code!r} in price list {price_list.id}")
        lines.append(
            LineItem(
                kind="addon",
                description=addon.description,
                qty=qty,
                unit=addon.unit,
                rate_cents=addon.unit_price_cents,
                amount_cents=addon.unit_price_cents * qty,
            )
        )
    for item in request.custom_items:
        lines.append(
            LineItem(
                kind="addon",
                description=item.description,
                qty=item.qty,
                unit="each",
                rate_cents=item.unit_price_cents,
                amount_cents=item.unit_price_cents * item.qty,
            )
        )
    return lines


def _override_lines(
    request: QuoteRequest, book: PriceBook, price_list: PriceList, sq_ft: Decimal
) -> tuple[list[LineItem], list[ReviewFlag]]:
    """Generic tenant override step (client-specific promotions live in tenant data)."""
    lines: list[LineItem] = []
    flags: list[ReviewFlag] = []
    for ov in book.overrides:
        if ov.kind == "free_item":
            if not ov.addon or request.addons.get(ov.addon, 0) <= 0:
                continue
            cond = ov.conditions
            measured = sq_ft
            if cond.area:
                area_sq_ft = _area_sq_ft(request, cond.area)
                if area_sq_ft is None:
                    flags.append(
                        ReviewFlag(
                            code="override_condition_assumed",
                            severity="low",
                            message=f"{ov.code}: no pieces given, so job sq ft was used for "
                            f"the {cond.area} condition.",
                        )
                    )
                else:
                    measured = area_sq_ft
            if cond.min_sq_ft is not None and measured < Decimal(str(cond.min_sq_ft)):
                continue
            addon = price_list.addons.get(ov.addon)
            if addon is None:
                raise PricingConfigError(f"override {ov.code} refers to unknown add-on")
            lines.append(
                LineItem(
                    kind="promo",
                    description=ov.description,
                    qty=1,
                    unit="each",
                    rate_cents=-addon.unit_price_cents,
                    amount_cents=-addon.unit_price_cents,
                )
            )
        elif ov.kind == "amount_off" and ov.code in request.promo_codes:
            if ov.amount_cents is None:
                raise PricingConfigError(f"override {ov.code} has no amount_cents")
            lines.append(
                LineItem(
                    kind="promo",
                    description=ov.description,
                    qty=1,
                    unit="each",
                    rate_cents=-ov.amount_cents,
                    amount_cents=-ov.amount_cents,
                )
            )
    return lines, flags


def price_quote(
    request: QuoteRequest,
    book: PriceBook,
    tax_table: TaxTable | None = None,
    today: date | None = None,
) -> Quote:
    """Price a confirmed QuoteRequest against a tenant's price book."""
    if request.tenant_id != book.tenant_id:
        raise PricingConfigError("request tenant does not match the price book tenant")

    flags: list[ReviewFlag] = []
    on = request.quote_date or today or date.today()
    price_list = book.active_price_list(on)

    try:
        resolved = resolve_material(
            request.material_category,
            request.material_name,
            specified_material=request.specified_material,
            override=request.material_override,
        )
    except UnsupportedMaterialError as exc:
        raise PricingConfigError(str(exc)) from exc
    if resolved.substituted:
        flags.append(
            ReviewFlag(code="material_substituted", severity="low", message=resolved.note or "")
        )
    request_for_pricing = request.model_copy(update={"material_category": resolved.category})
    band = price_list.material_band(resolved.category)
    if band is None:
        raise PricingConfigError(
            f"no price-book entry for {resolved.category.value} in price list {price_list.id}"
        )
    if band.thickness and band.thickness != request.thickness:
        flags.append(
            ReviewFlag(
                code="thickness_not_in_price_list",
                severity="medium",
                message=f"Price band is for {band.thickness}; job is {request.thickness}.",
            )
        )

    sq_ft = job_sq_ft(request)
    breakdown: list[LineItem] = []
    if request.pricing_mode is PricingMode.RATE:
        lines, mode_flags = _price_rate_mode(request_for_pricing, price_list, sq_ft, resolved.name)
        flags.extend(mode_flags)
    else:
        lines, breakdown = _price_cost_plus(request_for_pricing, book, sq_ft, resolved.name)

    lines.extend(_addon_lines(request, price_list))
    promo_lines, promo_flags = _override_lines(request, book, price_list, sq_ft)
    lines.extend(promo_lines)
    flags.extend(promo_flags)
    subtotal = sum(line.amount_cents for line in lines)

    state = request.project_state or book.default_state
    decision = decide_treatment(request, state)
    flags.extend(decision.flags)
    tax_cents = 0
    tax_note = decision.note
    if decision.taxable:
        if tax_table is None:
            raise TaxConfigError("taxable sale but no tax table loaded")
        rate_bps = tax_table.rate_bps(state or "", request.project_county)
        tax_cents = apply_bps(subtotal, rate_bps)
        where = f"{request.project_county} County, {state}" if request.project_county else state
        tax_note = f"{decision.note} Sales tax {rate_bps / 100:.2f}% ({where})."
    total = subtotal + tax_cents

    if request.terms_override is not None:
        template = TEMPLATES[request.terms_override]
    else:
        t = book.terms
        terms_kwargs = dict(
            small_job_max_sq_ft=t.small_job_max_sq_ft,
            large_job_min_sq_ft=t.large_job_min_sq_ft,
            large_job_min_cents=t.large_job_min_cents,
            customer_relationship=request.customer_relationship,
            is_contractor=request.customer_type is CustomerType.CONTRACTOR,
        )
        template = select_terms_for_job(float(sq_ft), total, **terms_kwargs)
        flags.extend(terms_flags_for_job(float(sq_ft), total, **terms_kwargs))
    schedule = payment_schedule(total, template)

    if (
        state == "OH"
        and request.property_use is PropertyUse.RESIDENTIAL
        and total > RESIDENTIAL_DEPOSIT_CAP_TOTAL_CENTS
        and len(schedule) > 1
        and schedule[0].amount_cents > apply_bps(total, RESIDENTIAL_DEPOSIT_CAP_BPS)
    ):
        flags.append(
            ReviewFlag(
                code="deposit_cap_orc_4722",
                severity="high",
                message="Residential job over $25,000: ORC 4722 limits the deposit to 10% "
                "(or up to 75% of special-order items). Adjust the terms or document "
                "special-order items.",
            )
        )
    if state == "OH" and request.property_use is PropertyUse.RESIDENTIAL:
        flags.append(
            ReviewFlag(
                code="three_day_cancel_notice",
                severity="low",
                message="If the contract is signed at the customer's home, ORC 1345.22 "
                "requires a 3-day right-to-cancel notice.",
            )
        )

    card_fee = card_total = None
    bps = book.payment.card_fee_bps
    if bps:
        card_fee = apply_bps(total, bps)
        card_total = total + card_fee
        if bps > VISA_SURCHARGE_CAP_BPS:
            flags.append(
                ReviewFlag(
                    code="card_fee_above_visa_cap",
                    severity="medium",
                    message="Visa caps credit-card surcharges at 3% and debit cards can't be "
                    "surcharged; check the card fee rate.",
                )
            )

    return Quote(
        tenant_id=request.tenant_id,
        request=request,
        line_items=lines,
        subtotal_cents=subtotal,
        tax_cents=tax_cents,
        total_cents=total,
        sq_ft=_fmt_sq_ft(sq_ft),
        material_name=resolved.name,
        material_note=resolved.note,
        price_list_id=price_list.id,
        tax_treatment=decision.treatment,
        tax_note=tax_note,
        terms_kind=template.kind,
        payment_schedule=schedule,
        card_fee_cents=card_fee,
        card_total_cents=card_total,
        internal_breakdown=breakdown,
        flags=flags,
    )
