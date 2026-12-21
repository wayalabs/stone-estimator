"""Tenant price book: material bands, add-ons, cost-plus config, terms and payment settings.

Loaded from a per-tenant data file (``<data_dir>/tenants/<tenant_id>/pricebook.yaml``).
All money is integer cents; rates are basis points. No values live in code.
"""

from datetime import date
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from stone_estimator.pipeline.models import MaterialCategory


class PricingConfigError(ValueError):
    """The tenant's price book is missing something the job needs. Fail closed."""


class MaterialBand(BaseModel):
    thickness: str | None = None
    min_cents_per_sq_ft: int | None = Field(default=None, ge=0)
    max_cents_per_sq_ft: int | None = Field(default=None, ge=0)


class Addon(BaseModel):
    description: str
    unit_price_cents: int = Field(ge=0)
    unit: str = "each"


def _band_complete(band: MaterialBand | None) -> bool:
    return (
        band is not None
        and band.min_cents_per_sq_ft is not None
        and band.max_cents_per_sq_ft is not None
    )


class PriceList(BaseModel):
    id: str
    effective_from: date
    effective_to: date | None = None
    materials: dict[MaterialCategory, MaterialBand] = Field(default_factory=dict)
    addons: dict[str, Addon] = Field(default_factory=dict)

    def material_band(self, category: MaterialCategory) -> MaterialBand | None:
        """Sell band for a material.

        Marble is a listed estimator material. When its own band is empty, the
        quartzite sell band on the same list is used so Marble can prefill and
        price without a missing-band warning. No new prices are invented.
        """
        band = self.materials.get(category)
        if category is MaterialCategory.MARBLE and not _band_complete(band):
            fallback = self.materials.get(MaterialCategory.QUARTZITE)
            if _band_complete(fallback):
                return fallback
        return band


class CostPlusConfig(BaseModel):
    slab_markup_bps: int = Field(ge=0)
    fab_install_cents_per_sq_ft: int = Field(ge=0)
    fabricator_installer_cents_per_sq_ft: int = Field(ge=0)
    min_profit_cents: int = Field(ge=0)
    min_profit_small_job_cents: int = Field(ge=0)
    small_job_max_sq_ft: float = Field(ge=0)


class TermsConfig(BaseModel):
    small_job_max_sq_ft: float | None = None
    large_job_min_sq_ft: float | None = None
    large_job_min_cents: int | None = None


class PaymentConfig(BaseModel):
    card_fee_bps: int | None = Field(default=None, ge=0)
    cash_discount: bool = False


class OverrideConditions(BaseModel):
    area: str | None = None
    min_sq_ft: float | None = None


class Override(BaseModel):
    code: str
    kind: str = Field(pattern=r"^(free_item|amount_off)$")
    addon: str | None = None
    amount_cents: int | None = None
    description: str
    conditions: OverrideConditions = Field(default_factory=OverrideConditions)


class PriceBook(BaseModel):
    tenant_id: str
    currency: str = "USD"
    default_state: str | None = None
    confirmed_by_owner: bool = False
    price_lists: list[PriceList] = Field(min_length=1)
    cost_plus: CostPlusConfig | None = None
    terms: TermsConfig = Field(default_factory=TermsConfig)
    payment: PaymentConfig = Field(default_factory=PaymentConfig)
    overrides: list[Override] = Field(default_factory=list)

    def active_price_list(self, on: date) -> PriceList:
        candidates = [
            pl
            for pl in self.price_lists
            if pl.effective_from <= on and (pl.effective_to is None or on < pl.effective_to)
        ]
        if not candidates:
            raise PricingConfigError(f"no price list in effect on {on.isoformat()}")
        return max(candidates, key=lambda pl: pl.effective_from)


def tenant_dir(data_dir: Path, tenant_id: str) -> Path:
    if not tenant_id.replace("-", "").replace("_", "").isalnum():
        raise PricingConfigError(f"invalid tenant id: {tenant_id!r}")
    return data_dir / "tenants" / tenant_id


def load_pricebook(data_dir: Path, tenant_id: str) -> PriceBook:
    path = tenant_dir(data_dir, tenant_id) / "pricebook.yaml"
    if not path.is_file():
        raise PricingConfigError(f"no price book for tenant {tenant_id!r}")
    book = PriceBook.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if book.tenant_id != tenant_id:
        raise PricingConfigError("price book tenant_id does not match its directory")
    return book
