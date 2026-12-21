"""Parse the preliminary-estimate form into a public check payload.

Every dimension is entered in inches. Square feet are derived here for the
page and again by the pricing engine, which rounds each piece up to a whole
square foot. The payload is the same shape ``POST /v1/estimate/check`` accepts.
It carries customer prices and job inputs only. Supplier costs, margins, and
price-list rows are never fields on this form.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from pydantic import ValidationError

from stone_estimator.config import Settings
from stone_estimator.db.session import validate_tenant_id
from stone_estimator.pipeline.disclosure import (
    QUARTZ_DISCLOSURE_REQUIRED,
    acknowledged_flag,
    is_quartz_category,
)
from stone_estimator.pipeline.materials import (
    UNSUPPORTED_MATERIAL_MESSAGE,
    is_solid_surface_spec,
)
from stone_estimator.pipeline.models import (
    CustomerRelationship,
    CustomerType,
    EstimateStage,
    JobType,
    MaterialCategory,
    QuoteRequest,
)
from stone_estimator.pipeline.pricebook import PriceBook, PricingConfigError
from stone_estimator.pipeline.pricing import round_sq_ft
from stone_estimator.tenant_config import load_tenant_pricebook

logger = logging.getLogger(__name__)

# Used when the form leaves a quote detail blank so a ballpark can still run.
# Saving refuses these sentinels until a person fills the real values in.
PLACEHOLDER_NAME = "Preliminary"
PLACEHOLDER_PROJECT = "Preliminary estimate"
PLACEHOLDER_ADDRESS = "Address pending"

_MATERIALS = (
    MaterialCategory.QUARTZ,
    MaterialCategory.GRANITE,
    MaterialCategory.QUARTZITE,
    MaterialCategory.MARBLE,
)
_MATERIAL_LABELS = {
    MaterialCategory.QUARTZ: "Quartz",
    MaterialCategory.GRANITE: "Granite",
    MaterialCategory.QUARTZITE: "Quartzite",
    MaterialCategory.MARBLE: "Marble",
}
_THICKNESS = ("2cm", "3cm")
# The estimator UI is stone-only. The API and database still accept the other trades.
STONE_JOB_TYPES = (JobType.COUNTERTOPS, JobType.BATHROOM)
_STONE_JOB_TYPE_VALUES = {item.value for item in STONE_JOB_TYPES}
_TEXT_LIMIT = 200
_MAX_MEASURE = Decimal("1000000")
_MAX_PRICE_CENTS = 1_000_000  # $10,000 per sq ft
_ADDON_CODE = re.compile(r"^[A-Za-z0-9_-]+$")
_PIECE_KEYS = ("piece_label", "piece_length_in", "piece_depth_in")


@dataclass
class AddonField:
    code: str
    description: str
    unit_price: str
    unit: str
    quantity: str = ""


@dataclass
class PieceField:
    label: str = ""
    length_in: str = ""
    depth_in: str = ""


@dataclass
class BookPrice:
    """Customer sell band from the price book. Not a supplier cost."""

    category: str
    label: str
    min_dollars: str | None
    max_dollars: str | None
    thickness: str | None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "category": self.category,
            "label": self.label,
            "min": self.min_dollars,
            "max": self.max_dollars,
            "thickness": self.thickness,
        }


@dataclass
class FormState:
    values: dict[str, str]
    pieces: list[PieceField] = field(default_factory=list)
    addons: list[AddonField] = field(default_factory=list)
    book_prices: list[BookPrice] = field(default_factory=list)
    price_books: list[str] = field(default_factory=list)
    price_list_id: str = ""
    size_note: str = ""
    price_filled: bool = False
    errors: list[str] = field(default_factory=list)
    request: QuoteRequest | None = None
    payload: dict | None = None


def inches_to_sq_ft(length_in: Decimal, depth_in: Decimal) -> Decimal:
    """Exact area in square feet, before the per-piece round-up."""
    return (length_in * depth_in) / Decimal(144)


def money_label(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def list_price_books(settings: Settings) -> list[str]:
    """Tenant ids offered in the price-book menu. Shop names are not included.

    Where config comes from the database, row-level security keeps one tenant from
    listing the others, so the menu is the default tenant alone. Elsewhere it is every
    tenant folder that has a price book file.
    """
    if settings.database_config_required:
        tenant_id = settings.public_estimate_tenant_id()
        return [tenant_id] if tenant_id else []
    root = settings.data_dir / "tenants"
    if not root.is_dir():
        return []
    found: list[str] = []
    for path in sorted(root.iterdir()):
        if not path.is_dir() or not (path / "pricebook.yaml").is_file():
            continue
        try:
            validate_tenant_id(path.name)
        except ValueError:
            continue
        found.append(path.name)
    return found


def _text(raw: Mapping[str, object], key: str) -> str:
    value = raw.get(key, "")
    if isinstance(value, list):
        value = value[-1] if value else ""
    if not isinstance(value, str):
        return ""
    return value.strip()


def _many(raw: Mapping[str, object], key: str) -> list[str]:
    value = raw.get(key)
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item if isinstance(item, str) else "" for item in value]
    return []


def _at(items: list[str], index: int) -> str:
    if index >= len(items):
        return ""
    return items[index].strip()


def _base_values(raw: Mapping[str, object], settings: Settings) -> dict[str, str]:
    splash = _text(raw, "backsplash_height_in")
    if "backsplash_height_in" not in raw:
        splash = "0"
    return {
        "tenant_id": _text(raw, "tenant_id") or (settings.public_estimate_tenant_id() or ""),
        "area": _text(raw, "area") or "Kitchen",
        "backsplash_height_in": splash,
        "material_category": _text(raw, "material_category") or MaterialCategory.QUARTZ.value,
        "material_name": _text(raw, "material_name"),
        "thickness": _text(raw, "thickness") or "3cm",
        "customer_type": _text(raw, "customer_type") or CustomerType.HOMEOWNER.value,
        "customer_relationship": (
            _text(raw, "customer_relationship") or CustomerRelationship.REPEAT.value
        ),
        "customer_name": _text(raw, "customer_name"),
        "job_type": _text(raw, "job_type") or JobType.COUNTERTOPS.value,
        "project_name": _text(raw, "project_name"),
        "project_address": _text(raw, "project_address"),
        "project_state": _text(raw, "project_state").upper(),
        "installed_price": _text(raw, "installed_price"),
        "quartz_disclosure_acknowledged": (
            "true" if acknowledged_flag(raw.get("quartz_disclosure_acknowledged")) else ""
        ),
    }


def _piece_rows(raw: Mapping[str, object]) -> list[PieceField]:
    if not any(key in raw for key in _PIECE_KEYS):
        return [PieceField(depth_in="25.5")]
    labels = _many(raw, "piece_label")
    lengths = _many(raw, "piece_length_in")
    depths = _many(raw, "piece_depth_in")
    count = max(len(labels), len(lengths), len(depths), 1)
    return [
        PieceField(
            label=_at(labels, index),
            length_in=_at(lengths, index),
            depth_in=_at(depths, index),
        )
        for index in range(count)
    ]


def _positive(raw: str, label: str, errors: list[str]) -> Decimal | None:
    if not raw:
        errors.append(f"{label} needs to be a number in inches.")
        return None
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        errors.append(f"{label} needs to be a number in inches.")
        return None
    if amount <= 0:
        errors.append(f"{label} needs to be greater than zero.")
        return None
    if amount > _MAX_MEASURE:
        errors.append(f"{label} is too large.")
        return None
    return amount


def _dollars_to_cents(raw: str, errors: list[str]) -> int | None:
    text = raw.replace("$", "").replace(",", "").strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        errors.append("Installed price needs to be dollars and cents, like 65.00.")
        return None
    if amount < 0:
        errors.append("Installed price can't be negative.")
        return None
    cents = amount.quantize(Decimal("0.01"))
    if cents != amount:
        errors.append("Installed price needs to be dollars and cents, like 65.00.")
        return None
    value = int(cents * 100)
    if value > _MAX_PRICE_CENTS:
        errors.append("Installed price is too large.")
        return None
    return value


def _quantity(raw: str, label: str, errors: list[str]) -> int:
    if not raw:
        return 0
    if not raw.isdigit():
        errors.append(f"{label} quantity needs to be a whole number.")
        return 0
    qty = int(raw)
    if qty > 1000:
        errors.append(f"{label} quantity is too large.")
        return 0
    return qty


def _limited(value: str, label: str, errors: list[str]) -> str:
    if len(value) > _TEXT_LIMIT:
        errors.append(f"{label} is too long.")
    return value


def _choice(value: str, allowed: set[str], label: str, errors: list[str]) -> None:
    if value not in allowed:
        errors.append(f"Choose a {label}.")


def _plain(amount: Decimal) -> str:
    rounded = amount.quantize(Decimal("0.01"))
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def resolve_estimate_tenant_id(
    requested: str,
    settings: Settings,
    *,
    session_tenant_id: str | None = None,
) -> str:
    """Tenant whose price book ``/estimate`` may load.

    A signed-in shop is bound to its session tenant. A signed-out caller in
    production cannot pick a tenant from the query string or the form; only the
    configured public default is used, and never the demo book.
    """
    if session_tenant_id:
        if settings.demo_tenant_blocked(session_tenant_id):
            return ""
        return session_tenant_id
    if settings.database_config_required:
        return settings.public_estimate_tenant_id() or ""
    return requested or settings.default_tenant_id


def _load_book(tenant_id: str, settings: Settings, errors: list[str]) -> PriceBook | None:
    if not tenant_id:
        errors.append("No price book is on file for that id.")
        return None
    try:
        validate_tenant_id(tenant_id)
    except ValueError:
        errors.append("Price book id uses letters, digits, '_' or '-' only.")
        return None
    try:
        return load_tenant_pricebook(settings, tenant_id)
    except PricingConfigError as exc:
        message = str(exc)
        if message.startswith("no price book"):
            errors.append("No price book is on file for that id.")
        else:
            errors.append("That price book can't be used for an estimate.")
        return None
    except Exception:
        logger.exception("could not read the price book for tenant %s", tenant_id)
        errors.append("Price books can't be read right now. Try again shortly.")
        return None


def _book_view(
    book: PriceBook, raw: Mapping[str, object], errors: list[str]
) -> tuple[list[BookPrice], list[AddonField], str]:
    try:
        price_list = book.active_price_list(date.today())
    except PricingConfigError:
        errors.append("That price book has no list in effect today.")
        return [], [], ""
    prices: list[BookPrice] = []
    for category in _MATERIALS:
        band = price_list.material_band(category)
        label = _MATERIAL_LABELS[category]
        if band is None or band.min_cents_per_sq_ft is None or band.max_cents_per_sq_ft is None:
            prices.append(BookPrice(category.value, label, None, None, None))
            continue
        prices.append(
            BookPrice(
                category=category.value,
                label=label,
                min_dollars=f"{band.min_cents_per_sq_ft / 100:.2f}",
                max_dollars=f"{band.max_cents_per_sq_ft / 100:.2f}",
                thickness=band.thickness,
            )
        )
    addons: list[AddonField] = []
    for code, addon in sorted(price_list.addons.items(), key=lambda item: item[1].description):
        if _ADDON_CODE.fullmatch(code) is None:
            continue
        addons.append(
            AddonField(
                code=code,
                description=addon.description,
                unit_price=money_label(addon.unit_price_cents),
                unit=addon.unit,
                quantity=_text(raw, f"addon_{code}"),
            )
        )
    return prices, addons, price_list.id


def _selected(prices: list[BookPrice], category: str) -> BookPrice | None:
    for price in prices:
        if price.category == category:
            return price
    return None


def _parse_pieces(rows: list[PieceField], area: str, splash: str, errors: list[str]) -> list[dict]:
    parsed: list[dict] = []
    for index, row in enumerate(rows, start=1):
        # A trailing draft often still has the default depth (25.5) and no length.
        # Skip that unused row when another piece is already complete.
        if not row.length_in and not row.label:
            continue
        if not row.length_in or not row.depth_in:
            errors.append(f"Piece {index} needs a length and a depth, in inches.")
            continue
        length = _positive(row.length_in, f"Piece {index} length", errors)
        depth = _positive(row.depth_in, f"Piece {index} depth", errors)
        if length is None or depth is None:
            continue
        label = row.label or f"Piece {index}"
        _limited(label, f"Piece {index} name", errors)
        parsed.append(
            {
                "area": area or "Kitchen",
                "label": label,
                "length_in": float(length),
                "depth_in": float(depth),
            }
        )
    if splash == "":
        height: Decimal | None = Decimal(0)
    else:
        try:
            height = Decimal(splash)
        except InvalidOperation:
            errors.append("Backsplash height needs to be a number in inches.")
            height = None
        else:
            if height < 0:
                errors.append("Backsplash height can't be negative.")
                height = None
            elif height > _MAX_MEASURE:
                errors.append("Backsplash height is too large.")
                height = None
    if height is not None and height > 0:
        if not parsed:
            errors.append("Enter a piece before adding a backsplash.")
        else:
            run = sum((Decimal(str(piece["length_in"])) for piece in parsed), Decimal(0))
            parsed.append(
                {
                    "area": "backsplash",
                    "label": "Backsplash",
                    "length_in": float(run),
                    "depth_in": float(height),
                }
            )
    return parsed


def _size_note(pieces: list[dict]) -> str:
    if not pieces:
        return ""
    parts: list[str] = []
    total = Decimal(0)
    for piece in pieces:
        length = Decimal(str(piece["length_in"]))
        depth = Decimal(str(piece["depth_in"]))
        exact = inches_to_sq_ft(length, depth)
        total += exact
        parts.append(
            f"{piece['label']} {_plain(length)} × {_plain(depth)} in ({_plain(exact)} sq ft)"
        )
    rounded = round_sq_ft(total)
    return f"{rounded} sq ft. " + "; ".join(parts) + "."


def prepare_form(
    raw: Mapping[str, object],
    settings: Settings,
    *,
    price: bool,
    prefill_book_price: bool = False,
) -> FormState:
    """Build the form state. ``price=True`` validates and prepares a check call."""
    values = _base_values(raw, settings)
    errors: list[str] = []
    for key, label in (
        ("customer_name", "Customer name"),
        ("project_name", "Project name"),
        ("project_address", "Project address"),
        ("material_name", "Color or material name"),
        ("area", "Area"),
    ):
        _limited(values[key], label, errors)
    _choice(values["material_category"], {item.value for item in _MATERIALS}, "material", errors)
    _choice(values["thickness"], set(_THICKNESS), "thickness", errors)
    if is_solid_surface_spec(values["material_name"], values["material_category"]):
        errors.append(UNSUPPORTED_MATERIAL_MESSAGE)
    if (
        price
        and is_quartz_category(values["material_category"])
        and values["quartz_disclosure_acknowledged"] != "true"
    ):
        errors.append(QUARTZ_DISCLOSURE_REQUIRED)
    _choice(values["job_type"], _STONE_JOB_TYPE_VALUES, "job type", errors)
    _choice(
        values["customer_type"],
        {item.value for item in CustomerType},
        "customer type",
        errors,
    )
    _choice(
        values["customer_relationship"],
        {item.value for item in CustomerRelationship},
        "new or repeat relationship",
        errors,
    )
    if values["project_state"] and (
        len(values["project_state"]) != 2 or not values["project_state"].isalpha()
    ):
        errors.append("State needs to be two letters, or left blank.")
    pieces = _piece_rows(raw)
    book = _load_book(values["tenant_id"], settings, errors)
    book_prices: list[BookPrice] = []
    addons: list[AddonField] = []
    price_list_id = ""
    if book is not None:
        book_prices, addons, price_list_id = _book_view(book, raw, errors)
        if prefill_book_price and not values["project_state"] and book.default_state:
            values["project_state"] = book.default_state
    filled = False
    band = _selected(book_prices, values["material_category"])
    if prefill_book_price and not values["installed_price"] and band and band.min_dollars:
        values["installed_price"] = band.min_dollars
        filled = True
    piece_errors: list[str] = []
    parsed = _parse_pieces(pieces, values["area"], values["backsplash_height_in"], piece_errors)
    if price:
        errors.extend(piece_errors)
        has_counter = any(piece["label"] != "Backsplash" for piece in parsed)
        if not has_counter and not piece_errors:
            errors.append("Enter each piece as length and depth in inches.")
    state = FormState(
        values=values,
        pieces=pieces,
        addons=addons,
        book_prices=book_prices,
        price_books=list_price_books(settings),
        price_list_id=price_list_id,
        size_note="" if piece_errors else _size_note(parsed),
        price_filled=filled,
        errors=errors,
    )
    if not price or state.errors:
        return state
    return _with_request(state, parsed)


def _with_request(state: FormState, parsed: list[dict]) -> FormState:
    values = state.values
    rate = _dollars_to_cents(values["installed_price"], state.errors)
    quantities: dict[str, int] = {}
    for addon in state.addons:
        qty = _quantity(addon.quantity, addon.description, state.errors)
        if qty > 0:
            quantities[addon.code] = qty
    if state.errors:
        return state
    material_name = values["material_name"] or values["material_category"].replace("_", " ").title()
    data: dict = {
        "tenant_id": values["tenant_id"],
        "customer": {"name": values["customer_name"] or PLACEHOLDER_NAME},
        "job_type": values["job_type"],
        "project_name": values["project_name"] or PLACEHOLDER_PROJECT,
        "project_address": values["project_address"] or PLACEHOLDER_ADDRESS,
        "material_category": values["material_category"],
        "material_name": material_name,
        "thickness": values["thickness"],
        "stage": EstimateStage.PRELIMINARY.value,
        "customer_type": values["customer_type"],
        "customer_relationship": values["customer_relationship"],
        "pieces": parsed,
        "addons": quantities,
    }
    if values["project_state"]:
        data["project_state"] = values["project_state"]
    if rate is not None:
        data["rate_cents_per_sq_ft"] = rate
    if is_quartz_category(values["material_category"]):
        data["quartz_disclosure_acknowledged"] = True
    try:
        request = QuoteRequest.model_validate(data)
    except ValidationError:
        state.errors.append("This estimate couldn't be read. Check the sizes and try again.")
        return state
    include = {
        "tenant_id",
        "customer",
        "job_type",
        "project_name",
        "project_address",
        "project_state",
        "material_category",
        "material_name",
        "thickness",
        "stage",
        "pieces",
        "customer_type",
        "customer_relationship",
        "addons",
        "rate_cents_per_sq_ft",
        "quartz_disclosure_acknowledged",
    }
    state.request = request
    state.payload = request.model_dump(mode="json", include=include, exclude_none=True)
    return state
