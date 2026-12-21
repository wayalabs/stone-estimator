import pytest

from stone_estimator.pipeline.materials import (
    UNSUPPORTED_MATERIAL_MESSAGE,
    UnsupportedMaterialError,
    resolve_material,
)
from stone_estimator.pipeline.models import MaterialCategory


def test_solid_surface_and_corian_are_rejected() -> None:
    with pytest.raises(UnsupportedMaterialError, match="natural stone and quartz only"):
        resolve_material(MaterialCategory.QUARTZ, "Corian Example White")
    with pytest.raises(UnsupportedMaterialError, match="Corian and solid surface"):
        resolve_material(MaterialCategory.OTHER, "Example", specified_material="DuPont CORIAN")
    with pytest.raises(UnsupportedMaterialError):
        resolve_material(
            MaterialCategory.MARBLE,
            "Solid Surface Glacier",
            specified_material="solid-surface",
            override=True,
        )
    assert "Corian" in UNSUPPORTED_MATERIAL_MESSAGE


def test_natural_stone_and_quartz_unchanged() -> None:
    result = resolve_material(
        MaterialCategory.GRANITE, "Example Granite", specified_material="Granite"
    )
    assert result.category is MaterialCategory.GRANITE
    assert result.name == "Example Granite"
    assert result.substituted is False


def test_chevron_is_a_material_category() -> None:
    assert MaterialCategory("chevron") is MaterialCategory.CHEVRON
