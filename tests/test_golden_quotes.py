"""Regression: recompute past issued/drafted quotes from the first tenant's price book.

Tolerance: exact to the cent (0 cents) on subtotal, tax, total, card total and every
installment. Inputs are taken from the quote log and the issued PDFs. A quote that can't
be reproduced is marked xfail with the reason; numbers are never fudged to pass.

Card-fee note: quotes from Oct 2026 used a 4% card fee. The tenant's current rate is TBD,
so these cases pass the historic rate explicitly.
"""

from datetime import date
from typing import Any

import pytest

from stone_estimator.pipeline.models import QuoteRequest, TaxTreatment, TermsKind
from stone_estimator.pipeline.pricebook import PriceBook
from stone_estimator.pipeline.pricing import price_quote
from stone_estimator.pipeline.tax import TaxTable

HISTORIC_CARD_FEE_BPS = 400


def req(**kw: Any) -> QuoteRequest:
    base: dict[str, Any] = {
        "tenant_id": "t001",
        "customer": {"name": "Past customer"},
        "project_name": "Past job",
        "project_address": "on file",
        "thickness": "3cm",
    }
    base.update(kw)
    return QuoteRequest.model_validate(base)


CASES: list[dict[str, Any]] = [
    {
        "id": "Q-1047-v7",  # residential OH, rate mode, legacy tax line, 2 vanity bowls
        "request": dict(
            quote_date=date(2026, 10, 27),
            project_state="OH",
            project_county="Hamilton",
            material_category="quartz",
            material_name="Attached Sand Quartz",
            sq_ft_override=59,
            rate_cents_per_sq_ft=6800,
            addons={"vanity_bowl_ceramic": 2, "vanity_sink_cutout": 2},
            custom_items=[
                {
                    "description": "16-ga single-bowl sink (model on quote)",
                    "unit_price_cents": 27500,
                }
            ],
            tax_treatment_override="retail_sale",
        ),
        "card_fee_bps": HISTORIC_CARD_FEE_BPS,
        "subtotal": 453_700,
        "tax": 35_389,
        "total": 489_089,
        "card_total": 508_653,
        "schedule": [244_545, 244_544],
        "terms": TermsKind.FIFTY_FIFTY,
    },
    {
        "id": "Q-1048-v7",  # KY, cost-plus, 2 slabs, backsplash outlets, counterbalances
        "request": dict(
            quote_date=date(2026, 10, 30),
            project_state="KY",
            material_category="granite",
            material_name="Bermuda Granite",
            sq_ft_override=78,
            pricing_mode="cost_plus",
            slab_count=2,
            slab_unit_cost_cents=252_000,
            addons={"kitchen_sink_cutout": 1, "outlet_cutout": 4, "counterbalance": 2},
        ),
        "card_fee_bps": HISTORIC_CARD_FEE_BPS,
        "subtotal": 950_600,
        "tax": 0,
        "total": 950_600,
        "card_total": 988_624,
        # 78 sq ft is over the 70 sq ft cutoff, so the deposit is 60/40.
        "schedule": [570_360, 380_240],
        "terms": TermsKind.SIXTY_FORTY,
    },
    {
        "id": "Q-1049-v4",  # Method B two-slab backup version (on hold, kept as -v4)
        "request": dict(
            quote_date=date(2026, 10, 30),
            project_state="KY",
            material_category="granite",
            material_name="Bermuda Granite",
            sq_ft_override=53,
            pricing_mode="cost_plus",
            slab_count=2,
            slab_unit_cost_cents=252_000,
            addons={"kitchen_sink_cutout": 1},
        ),
        "card_fee_bps": HISTORIC_CARD_FEE_BPS,
        "subtotal": 810_600,
        "tax": 0,
        "total": 810_600,
        "card_total": 843_024,
        "schedule": [405_300, 405_300],
        "terms": TermsKind.FIFTY_FIFTY,
    },
    {
        "id": "Q-1049-v5",  # blended rate carried over from Q-1048 (9,506 / 78 = 121.87)
        "request": dict(
            quote_date=date(2026, 10, 30),
            project_state="KY",
            material_category="granite",
            material_name="Bermuda Granite",
            sq_ft_override=53,
            rate_cents_per_sq_ft=12_187,
        ),
        "card_fee_bps": HISTORIC_CARD_FEE_BPS,
        "subtotal": 645_911,
        "tax": 0,
        "total": 645_911,
        "card_total": 671_747,
        "schedule": [322_956, 322_955],
        "terms": TermsKind.FIFTY_FIFTY,
    },
    {
        "id": "Q-1050-v3",  # cost-plus, one jumbo slab, slab transport as its own line
        "request": dict(
            quote_date=date(2026, 10, 30),
            project_state="KY",
            material_category="granite",
            material_name="Bermuda Granite",
            sq_ft_override=53,
            pricing_mode="cost_plus",
            slab_count=1,
            slab_unit_cost_cents=288_400,
            addons={"kitchen_sink_cutout": 1},
            custom_items=[{"description": "Slab transportation", "unit_price_cents": 30_000}],
        ),
        "card_fee_bps": HISTORIC_CARD_FEE_BPS,
        "subtotal": 581_880,
        "tax": 0,
        "total": 581_880,
        "card_total": 605_155,
        "schedule": [290_940, 290_940],
        "terms": TermsKind.FIFTY_FIFTY,
    },
    {
        "id": "Q-1051",  # contractor, KY, rate mode, cutouts and free sink included in rate
        "request": dict(
            quote_date=date(2026, 11, 4),
            project_state="KY",
            customer_type="contractor",
            material_category="quartz",
            material_name="Calacatta quartz",
            sq_ft_override=96,
            rate_cents_per_sq_ft=7600,
        ),
        "subtotal": 729_600,
        "tax": 0,
        "total": 729_600,
        "card_total": None,
        # 96 sq ft is over the 70 sq ft cutoff. Relationship is unset, so the
        # larger-job rule (not the new-contractor rule) makes this 60/40.
        "schedule": [437_760, 291_840],
        "terms": TermsKind.SIXTY_FORTY,
    },
    {
        "id": "Q-1052",  # commercial OH, contractor, Carrara-look quartz, 7 sq ft
        "request": dict(
            quote_date=date(2026, 11, 11),
            project_state="OH",
            customer_type="contractor",
            property_use="commercial",
            material_category="quartz",
            material_name="Carrara-look quartz",
            sq_ft_override=7,
            rate_cents_per_sq_ft=6200,
            addons={"onsite_sink_cutout_existing_top": 1},
        ),
        "subtotal": 68_400,
        "tax": 0,
        "total": 68_400,
        "card_total": None,
        "schedule": [68_400],
        "terms": TermsKind.LUMP_SUM,
    },
    {
        "id": "Q-1053",  # residential OH via GC, high-tier stone, 60/40 set by hand
        "request": dict(
            quote_date=date(2026, 11, 11),
            project_state="OH",
            customer_type="contractor",
            material_category="quartzite",
            material_name="High-tier stone (owner to select)",
            sq_ft_override=106,
            rate_cents_per_sq_ft=12_000,
            addons={"kitchen_sink_cutout": 1, "vanity_sink_cutout": 1},
            terms_override="sixty_forty",
        ),
        "subtotal": 1_302_000,
        "tax": 0,
        "total": 1_302_000,
        "card_total": None,
        "schedule": [781_200, 520_800],
        "terms": TermsKind.SIXTY_FORTY,
    },
]


def skip_without_cost_plus(book: PriceBook, request: dict[str, Any]) -> None:
    """The repo copy of the book has no cost-plus settings; the private copy does."""
    if request.get("pricing_mode") == "cost_plus" and book.cost_plus is None:
        pytest.skip("needs the private price book: set STONE_ESTIMATOR_PRIVATE_DATA_DIR")


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_past_quote_reproduces_to_the_cent(
    case: dict[str, Any], t001_book: PriceBook, tax_table: TaxTable
) -> None:
    skip_without_cost_plus(t001_book, case["request"])
    # Pin the card fee to what the historic quote used (None = no card line), so the
    # tenant's current rate doesn't change past quotes.
    payment = t001_book.payment.model_copy(update={"card_fee_bps": case.get("card_fee_bps")})
    book = t001_book.model_copy(update={"payment": payment})
    quote = price_quote(req(**case["request"]), book, tax_table)
    assert quote.subtotal_cents == case["subtotal"]
    assert quote.tax_cents == case["tax"]
    assert quote.total_cents == case["total"]
    assert quote.card_total_cents == case["card_total"]
    assert [i.amount_cents for i in quote.payment_schedule] == case["schedule"]
    assert quote.terms_kind is case["terms"]


def test_q1047_legacy_tax_line_is_flagged(t001_book: PriceBook, tax_table: TaxTable) -> None:
    """Q-1047 showed a 7.8% tax line on an installed residential job. Under the researched
    construction-contract rule there would be no tax line, so reproducing it needs a hand
    override, which raises a high-severity flag."""
    case = CASES[0]
    quote = price_quote(req(**case["request"]), t001_book, tax_table)
    assert quote.tax_treatment is TaxTreatment.RETAIL_SALE
    assert "tax_treatment_override" in {f.code for f in quote.flags}
    default = price_quote(
        req(**{**case["request"], "tax_treatment_override": None}), t001_book, tax_table
    )
    assert default.tax_treatment is TaxTreatment.CONSTRUCTION_CONTRACT
    assert default.tax_cents == 0
    assert default.total_cents == 453_700  # equals the historic cash/Zelle price


def test_q1050_cost_plus_clears_profit_floor(t001_book: PriceBook, tax_table: TaxTable) -> None:
    skip_without_cost_plus(t001_book, CASES[4]["request"])
    quote = price_quote(req(**CASES[4]["request"]), t001_book, tax_table)
    assert "Minimum job adjustment" not in {b.description for b in quote.internal_breakdown}
    assert all(not b.shown_on_quote for b in quote.internal_breakdown)


def test_q1052_quartz_fixture_flag(t001_book: PriceBook, tax_table: TaxTable) -> None:
    quote = price_quote(req(**CASES[6]["request"]), t001_book, tax_table)
    codes = {f.code for f in quote.flags}
    assert "possible_business_fixture" in codes
    assert quote.material_name == "Carrara-look quartz"


@pytest.mark.xfail(
    reason="Q-1052 as first logged ($584.00, field cut-out $150) was superseded by the issued "
    "PDF ($684.00, $250 cut-out per the Nov 11 standing rule); the $150 figure is not on any "
    "price list in effect on Nov 11.",
    strict=True,
)
def test_q1052_logged_draft_amount(t001_book: PriceBook, tax_table: TaxTable) -> None:
    quote = price_quote(req(**CASES[6]["request"]), t001_book, tax_table)
    assert quote.total_cents == 58_400


@pytest.mark.xfail(
    reason="Q-1050 v1 ($5,082.00): the quote log does not record the slab cost used for v1, "
    "so its inputs can't be rebuilt.",
    strict=True,
)
def test_q1050_v1_inputs_not_recorded() -> None:
    raise AssertionError("inputs for Q-1050 v1 are not recorded")


@pytest.mark.xfail(
    reason="Q-1054 is a tile-labor quote (floor tile $13/sf + cement board $2.50/sf); tile is "
    "outside the countertop estimator's scope and has no price-book entry.",
    strict=True,
)
def test_q1054_tile_labor_out_of_scope(t001_book: PriceBook, tax_table: TaxTable) -> None:
    quote = price_quote(
        req(
            quote_date=date(2026, 11, 11),
            project_state="OH",
            material_category="other",
            material_name="Tile labor",
            sq_ft_override=80,
            rate_cents_per_sq_ft=1300,
        ),
        t001_book,
        tax_table,
    )
    assert quote.total_cents == 124_000
