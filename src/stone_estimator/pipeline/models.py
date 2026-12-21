"""Typed models shared by the pipeline stages.

Money is stored as integer cents. No tenant-specific values live in code:
prices, terms and branding come from each tenant's configuration.
"""

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field, HttpUrl


class MaterialCategory(StrEnum):
    QUARTZ = "quartz"
    GRANITE = "granite"
    QUARTZITE = "quartzite"
    MARBLE = "marble"
    CHEVRON = "chevron"  # TODO: category and price band to be defined (see HANDOFF.md open items)
    OTHER = "other"


class JobType(StrEnum):
    """The trade a job belongs to. Used to track and filter work; pricing is unchanged."""

    COUNTERTOPS = "countertops"
    BATHROOM = "bathroom"
    FLOORING = "flooring"
    GENERAL_REMODEL = "general_remodel"
    HOUSE_MODIFICATION = "house_modification"


class PricingMode(StrEnum):
    RATE = "rate"  # price per sq ft chosen within the tenant's band for the material
    COST_PLUS = "cost_plus"  # slab cost + tenant markup + per-sq-ft labor, with a profit floor


class SaleType(StrEnum):
    INSTALLED = "installed"  # design + material + fabrication + installation as one service
    MATERIAL_ONLY = "material_only"
    FABRICATION_ONLY = "fabrication_only"


class CustomerType(StrEnum):
    """Who the sale is to. Used for tax treatment and as the contractor flag
    for deposit terms (new contractors pay 60/40).
    """

    HOMEOWNER = "homeowner"
    CONTRACTOR = "contractor"
    BUSINESS = "business"


class CustomerRelationship(StrEnum):
    """New vs repeat. Combined with customer_type to pick the deposit split."""

    NEW = "new"
    REPEAT = "repeat"


class EstimateStage(StrEnum):
    """When in the job the estimate is made.

    Preliminary is the default when no drawing or measured takeoff is
    attached. It leads with ballpark supplier budget options and accepts
    a rough size. Final uses a measured takeoff and the price book; budget
    options are optional. Deposit and card-fee rules are the same in both.
    """

    PRELIMINARY = "preliminary"
    FINAL = "final"


class PropertyUse(StrEnum):
    RESIDENTIAL = "residential"
    COMMERCIAL = "commercial"


class TaxTreatment(StrEnum):
    CONSTRUCTION_CONTRACT = "construction_contract"  # no tax line; contractor pays tax on materials
    RETAIL_SALE = "retail_sale"  # taxable sale to the customer; tax line at the local rate
    BUSINESS_FIXTURE = "business_fixture"  # taxable; installed fixture for a business
    NEEDS_REVIEW = "needs_review"  # not decided by the rules; no tax line until a person decides


class TermsKind(StrEnum):
    FIFTY_FIFTY = "fifty_fifty"
    LUMP_SUM = "lump_sum"
    SIXTY_FORTY = "sixty_forty"


class Customer(BaseModel):
    name: str
    company: str | None = None
    email: str | None = None
    phone: str | None = None
    billing_address: str | None = None


class Piece(BaseModel):
    area: str = Field(description="Room or area, e.g. 'Kitchen'")
    label: str = Field(description="Piece name, e.g. 'Island'")
    length_in: float = Field(gt=0)
    depth_in: float = Field(gt=0)
    tentative: bool = False


class CustomItem(BaseModel):
    """A one-off priced line for this job (e.g. a specific sink model, slab transport)."""

    description: str
    qty: int = Field(default=1, ge=1)
    unit_price_cents: int = Field(ge=0)


class QuoteRequest(BaseModel):
    """Confirmed job inputs. Pricing runs only on a confirmed QuoteRequest."""

    tenant_id: str
    customer: Customer
    project_name: str
    project_address: str
    job_type: JobType = Field(
        default=JobType.COUNTERTOPS,
        description="Trade this job belongs to; saved quotes can be listed by it",
    )
    project_state: str | None = Field(
        default=None,
        pattern=r"^[A-Z]{2}$",
        description="Two-letter state for tax lookup; None means the tenant's default state",
    )
    project_county: str | None = Field(
        default=None, description="County for the local sales-tax rate on taxable sales"
    )
    quote_date: date | None = Field(
        default=None, description="Selects the price list in effect; None means today"
    )
    material_category: MaterialCategory
    material_name: str
    specified_material: str | None = Field(
        default=None, description="Material as written in the spec or drawings"
    )
    material_override: bool = Field(
        default=False,
        description="Kept so historical quote snapshots still parse; unused for new estimates",
    )
    quartz_disclosure_acknowledged: bool = Field(
        default=False,
        description=(
            "True when the customer acknowledged the quartz silica, heat, and chemical disclosure"
        ),
    )
    thickness: str = Field(pattern=r"^(2cm|3cm)$")
    stage: EstimateStage | None = Field(
        default=None,
        description=(
            "preliminary or final; default is preliminary unless a drawing "
            "or measured takeoff is attached"
        ),
    )
    has_drawing: bool = Field(
        default=False,
        description="True when a drawing is attached to this estimate",
    )
    measured_takeoff: bool = Field(
        default=False,
        description="True when a measured takeoff is attached to this estimate",
    )
    approx_sq_ft: float | None = Field(
        default=None,
        gt=0,
        description="Rough size for a preliminary estimate, in square feet",
    )
    approx_linear_ft: float | None = Field(
        default=None,
        gt=0,
        description="Rough run length in linear feet, used with approx_depth_in",
    )
    approx_depth_in: float | None = Field(
        default=None,
        gt=0,
        description="Rough depth in inches, used with approx_linear_ft",
    )
    pieces: list[Piece] = Field(default_factory=list)
    sq_ft_override: float | None = Field(default=None, gt=0)
    pricing_mode: PricingMode = PricingMode.RATE
    rate_cents_per_sq_ft: int | None = Field(
        default=None, ge=0, description="Rate mode: price per sq ft chosen by the estimator"
    )
    slab_count: int | None = Field(default=None, ge=1)
    slab_unit_cost_cents: int | None = Field(
        default=None, ge=0, description="Cost-plus mode: supplier cost per slab, after promos"
    )
    supplier_tax_bps: int = Field(
        default=0, ge=0, description="Cost-plus mode: sales tax paid to the supplier, basis points"
    )
    addons: dict[str, int] = Field(
        default_factory=dict,
        description="Add-on code -> quantity (cutouts, edges, splash, removal)",
    )
    custom_items: list[CustomItem] = Field(default_factory=list)
    promo_codes: list[str] = Field(default_factory=list)
    sale_type: SaleType = SaleType.INSTALLED
    customer_type: CustomerType = CustomerType.HOMEOWNER
    customer_relationship: CustomerRelationship | None = Field(
        default=None,
        description="new or repeat; used with customer_type to pick 50/50 vs 60/40",
    )
    property_use: PropertyUse = PropertyUse.RESIDENTIAL
    business_fixture: bool = Field(
        default=False, description="Installed counter is a fixture used in a business (taxable)"
    )
    tax_treatment_override: TaxTreatment | None = Field(
        default=None, description="Per-job override of the tax rules; always raises a review flag"
    )
    terms_override: TermsKind | None = None
    notes: str | None = None


class LineItem(BaseModel):
    kind: str = Field(description="material | labor | addon | promo | adjustment | tax | fee")
    description: str
    qty: float
    unit: str
    rate_cents: int
    amount_cents: int
    tentative: bool = False
    shown_on_quote: bool = True


class ReviewFlag(BaseModel):
    code: str
    severity: str = Field(pattern=r"^(low|medium|high)$")
    message: str


class PaymentInstallment(BaseModel):
    label: str
    amount_cents: int


def resolve_stage(request: QuoteRequest) -> EstimateStage:
    """Return the estimate stage, defaulting to preliminary.

    An explicit stage wins. Otherwise a drawing or measured takeoff
    makes the estimate final; everything else is preliminary.
    """
    if request.stage is not None:
        return request.stage
    if request.has_drawing or request.measured_takeoff:
        return EstimateStage.FINAL
    return EstimateStage.PRELIMINARY


class Quote(BaseModel):
    tenant_id: str
    quote_number: str | None = None
    request: QuoteRequest
    line_items: list[LineItem]
    subtotal_cents: int
    tax_cents: int = 0
    total_cents: int
    sq_ft: float | None = None
    material_name: str | None = None
    material_note: str | None = None
    price_list_id: str | None = None
    tax_treatment: TaxTreatment | None = None
    tax_note: str | None = None
    terms_kind: TermsKind | None = None
    payment_schedule: list[PaymentInstallment] = Field(default_factory=list)
    card_fee_cents: int | None = None
    card_total_cents: int | None = None
    internal_breakdown: list[LineItem] = Field(
        default_factory=list, description="Cost-plus build-up; internal only, never rendered"
    )
    flags: list[ReviewFlag] = Field(default_factory=list)
    valid_through: date | None = None
    approved: bool = False


class BrandTerm(BaseModel):
    """One bullet in the quote's terms block. ``body`` may use ``{placeholders}``."""

    title: str
    body: str


class BrandProfile(BaseModel):
    """Per-tenant branding, applied only when a quote is rendered.

    Loaded from the tenant's branding config at render time. Nothing else reads it.
    """

    company_name: str
    legal_name: str | None = None
    wordmark: str | None = Field(
        default=None,
        description="Header line 1. Defaults to company_name in capitals.",
    )
    wordmark_sub: str | None = Field(
        default=None,
        description="Header line 2, small caps under the wordmark.",
    )
    tagline: str | None = None
    logo_url: HttpUrl | None = None
    logo_path: str | None = Field(default=None, description="Local logo image (PNG/JPG)")
    primary_color: str = Field(default="#111827", pattern=r"^#[0-9A-Fa-f]{6}$")
    accent_color: str = Field(default="#6B7280", pattern=r"^#[0-9A-Fa-f]{6}$")
    heading_font: str | None = None
    body_font: str | None = None
    # Exact files inside brand/, preferred over name matching. Name matching
    # skips *VariableFont* files, which render a light default instance.
    heading_font_file: str | None = None
    body_font_file: str | None = None
    body_bold_font_file: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None
    website: HttpUrl | None = None
    address: str | None = None
    quote_number_prefix: str = "Q"
    closing_text: str | None = None
    cash_note: str | None = Field(
        default=None,
        description="Optional note under Cash or Zelle on the payment box.",
    )
    terms: list[BrandTerm] = Field(
        default_factory=list,
        description="Terms bullets. A payment bullet from the quote schedule is always added.",
    )
    mark_placement: str | None = Field(
        default=None,
        description="Branding-kit slot: where a secondary mark (e.g. a chevron) sits; TBD",
    )
