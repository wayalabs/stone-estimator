"""Quartz silica, heat, and chemical disclosure shown on estimates and quotes."""

from stone_estimator.pipeline.models import MaterialCategory, Quote, QuoteRequest

QUARTZ_DISCLOSURE_REQUIRED = (
    "Acknowledge the quartz silica, heat, and chemical disclosure before "
    "requesting a quartz estimate."
)

QUARTZ_DISCLOSURE_NOTE = (
    "Quartz Disclosure: the customer acknowledged that engineered quartz contains "
    "high crystalline silica and that its resin binders can scorch, discolor, or "
    "react with high heat and harsh chemicals. Natural stone such as granite, "
    "marble, soapstone, or quartzite is encouraged as an alternative."
)


def is_quartz_category(category: MaterialCategory | str | None) -> bool:
    if category is None:
        return False
    value = category.value if isinstance(category, MaterialCategory) else str(category)
    return value == MaterialCategory.QUARTZ.value


def quartz_disclosure_missing(request: QuoteRequest) -> bool:
    return is_quartz_category(request.material_category) and not (
        request.quartz_disclosure_acknowledged
    )


def quartz_disclosure_note(quote: Quote) -> str | None:
    if is_quartz_category(quote.request.material_category):
        return QUARTZ_DISCLOSURE_NOTE
    return None


def acknowledged_flag(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, list):
        return any(acknowledged_flag(item) for item in raw)
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in {"1", "true", "on", "yes"}
