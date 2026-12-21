"""Turn a check response into customer-facing view data.

Supplier unit costs, margins, cost-plus build-ups, and price-list file paths
are dropped here. Dollar amounts are the totals the check endpoint already
returns.
"""

from __future__ import annotations

from stone_estimator.api.estimate import CheckResponse
from stone_estimator.pipeline.models import ReviewFlag, TermsKind
from stone_estimator.pipeline.terms import TEMPLATES, payment_schedule
from stone_estimator.stone.merge import BALLPARK_DISCLAIMER

_TIER_LABELS = {"good": "Good", "better": "Better", "best": "Best"}
_HIDDEN_CODES = {
    "sourcing_no_waste_factor",
    "sourcing_possibly_understated",
    "sourcing_price_adjusted",
    "sourcing_unit_assumed",
    "sourcing_price_stale",
    "sourcing_ballpark",
}
_HIDDEN_PHRASES = (
    "representative cost",
    "representative price",
    "basis point",
    "slab cost",
    "markup",
    "margin",
    "internal breakdown",
    "cost-plus",
    "cost plus",
    "supplier unit",
    "unit cost",
)
_FRIENDLY = {
    "no_firm_total": (
        "There isn't a firm price yet. Enter an installed price per square foot "
        "when you want a quote you can save. The budget options stay a ballpark."
    ),
    "preliminary_estimate": "Ballpark estimate, before a drawing or a measured takeoff.",
}


def format_cents(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def _sq_ft(value: float | None) -> str | None:
    if value is None:
        return None
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def _needs_review(flag: ReviewFlag) -> bool:
    text = f"{flag.code} {flag.message}".lower().replace("_", " ")
    return "needs review" in text


def _visible(flag: ReviewFlag) -> bool:
    if flag.code in _HIDDEN_CODES:
        return False
    if any(phrase in flag.message.lower() for phrase in _HIDDEN_PHRASES):
        return _needs_review(flag)
    return True


def _flag_view(flag: ReviewFlag) -> dict[str, str | bool]:
    message = _FRIENDLY.get(flag.code, flag.message)
    return {
        "code": flag.code,
        "message": message,
        "needs_review": _needs_review(flag) or "needs review" in message.lower(),
    }


def _deposit_from_terms(total_cents: int, terms: TermsKind | None) -> list[dict[str, str]]:
    if terms is None:
        return []
    template = TEMPLATES.get(terms)
    if template is None:
        return []
    return [
        {"label": item.label, "amount": format_cents(item.amount_cents)}
        for item in payment_schedule(total_cents, template)
    ]


def _collect_flags(flags: list[ReviewFlag]) -> tuple[list[dict], list[dict]]:
    review: list[dict] = []
    notes: list[dict] = []
    seen: set[str] = set()
    for flag in flags:
        if not _visible(flag) or flag.code in seen:
            continue
        seen.add(flag.code)
        view = _flag_view(flag)
        if view["needs_review"]:
            review.append(view)
        else:
            notes.append(view)
    return review, notes


def present_check(response: CheckResponse) -> dict:
    """Public view model for the estimate page. No supplier cost fields."""
    review, notes = _collect_flags(list(response.warnings))
    options: list[dict] = []
    budget = response.budget_options
    disclaimer = BALLPARK_DISCLAIMER
    if budget is not None:
        disclaimer = budget.disclaimer or disclaimer
        for option in budget.options:
            extra_review, extra_notes = _collect_flags(list(option.flags))
            for item in extra_review:
                if item["code"] not in {flag["code"] for flag in review}:
                    review.append(item)
            for item in extra_notes:
                if item["code"] not in {flag["code"] for flag in notes}:
                    notes.append(item)
            card_fee = card_total = None
            if option.card_option is not None:
                card_fee = format_cents(option.card_option.fee_cents)
                card_total = format_cents(option.card_option.total_cents)
            tier = option.tier if option.tier in _TIER_LABELS else "good"
            also = [alt.printed_name for alt in option.also_available_from if alt.printed_name]
            rate = option.installed_rate_cents
            options.append(
                {
                    "tier": tier,
                    "tier_label": _TIER_LABELS[tier],
                    "example_color": option.example_color,
                    "installed_rate": f"{rate / 100:.2f}" if rate is not None else "",
                    "installed_rate_cents": rate,
                    "total": format_cents(option.total_cents),
                    "total_cents": option.total_cents,
                    "cash_total": format_cents(option.cash_or_zelle_total_cents),
                    "card_fee": card_fee,
                    "card_total": card_total,
                    "stale": option.stale,
                    "deposit": _deposit_from_terms(option.total_cents, option.terms),
                    "also_available": also,
                }
            )
    lines = [
        {
            "description": item.description,
            "qty": f"{item.qty:g}",
            "unit": item.unit,
            "amount": format_cents(item.amount_cents),
        }
        for item in response.line_items
        if item.shown_on_quote
    ]
    card_fee = card_total = None
    if response.card_option is not None:
        card_fee = format_cents(response.card_option.fee_cents)
        card_total = format_cents(response.card_option.total_cents)
    tax_note = None
    if response.tax is not None:
        tax_note = response.tax.note
        treatment = response.tax.treatment
        if treatment is not None and treatment.value == "needs_review":
            already = any("needs review" in str(item["message"]).lower() for item in review)
            if tax_note and not already:
                review.append(
                    {
                        "code": "tax_needs_review",
                        "message": tax_note,
                        "needs_review": True,
                    }
                )
    return {
        "stage": "Preliminary" if response.stage.value == "preliminary" else "Final",
        "sq_ft": _sq_ft(response.sq_ft),
        "material": response.material,
        "disclaimer": disclaimer,
        "options": options,
        "empty_options": not options,
        "lines": lines,
        "total": format_cents(response.total_cents) if response.total_cents is not None else None,
        "card_fee": card_fee,
        "card_total": card_total,
        "deposit": [
            {"label": item.label, "amount": format_cents(item.amount_cents)}
            for item in response.deposit_schedule
        ],
        "needs_review": review,
        "notes": notes,
        "blocks_approval": response.blocks_approval,
        "tax_note": tax_note,
        "disclosure": response.disclosure,
    }
