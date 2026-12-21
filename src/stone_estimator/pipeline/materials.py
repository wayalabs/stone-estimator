"""Material rules that apply before pricing.

Natural stone and quartz are estimated. Corian and other solid-surface
products are rejected on new estimates. Historical stored quotes are still
readable from their frozen snapshots.
"""

import re

from pydantic import BaseModel

from stone_estimator.pipeline.models import MaterialCategory

UNSUPPORTED_MATERIAL_MESSAGE = (
    "This estimator prices natural stone and quartz only. "
    "Corian and solid surface are not estimated."
)

_SOLID_SURFACE = re.compile(r"corian|solid[\s_-]*surface", re.IGNORECASE)


class UnsupportedMaterialError(ValueError):
    """The requested material is outside natural stone and quartz."""


class ResolvedMaterial(BaseModel):
    category: MaterialCategory
    name: str
    substituted: bool
    note: str | None = None


def is_solid_surface_spec(*values: str | None) -> bool:
    return any(bool(value) and _SOLID_SURFACE.search(value) for value in values)


def reject_unsupported_material(
    name: str | None = None,
    specified_material: str | None = None,
) -> None:
    if is_solid_surface_spec(name, specified_material):
        raise UnsupportedMaterialError(UNSUPPORTED_MATERIAL_MESSAGE)


def resolve_material(
    category: MaterialCategory,
    name: str,
    specified_material: str | None = None,
    override: bool = False,
) -> ResolvedMaterial:
    """Return the material used for pricing.

    ``override`` is kept so historical request payloads still parse. New
    estimates never quote Corian or solid surface, with or without override.
    """
    del override
    reject_unsupported_material(name, specified_material)
    return ResolvedMaterial(category=category, name=name, substituted=False)
