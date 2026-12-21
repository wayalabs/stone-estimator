"""Guards: no customer branding or tenant names in the codebase."""

import re

import yaml

from tests.conftest import DATA_DIR, REPO_ROOT

FORBIDDEN = re.compile(r"urban\s*stone|urbanstone|\bUSC\b|amazon granite|\bC\s*&\s*E\b", re.I)
BRAND_DIR = DATA_DIR / "branding"
STATIC_BRAND = REPO_ROOT / "src" / "stone_estimator" / "web" / "static" / "brand"


def test_no_tenant_branding_in_source_tests_or_data() -> None:
    hits = []
    for folder in ("src", "data", "migrations", "tests"):
        for path in (REPO_ROOT / folder).rglob("*"):
            if path.suffix not in {".py", ".yaml", ".yml", ".json", ".ini", ".mako"}:
                continue
            if path.name == "test_brand_free_core.py":
                continue
            if FORBIDDEN.search(path.read_text(encoding="utf-8")):
                hits.append(str(path.relative_to(REPO_ROOT)))
    assert hits == []


def test_branding_kit_is_located_and_separate() -> None:
    kit = yaml.safe_load((BRAND_DIR / "kit-placeholder.yaml").read_text())
    assert kit["kit_status"] == "located"
    assert set(kit) >= {"logo", "colors", "typography", "chevron_mark"}
    assert kit["logo"]["primary"] == "svg/inchquote-lockup.svg"
    assert kit["logo"]["icon"] == "svg/inchquote-mark.svg"
    assert kit["colors"]["primary"] == "#161616"
    assert kit["colors"]["accent"] == "#C2622D"
    assert kit["colors"]["neutral"] == "#D9D6CF"
    assert kit["typography"]["heading_font"] == "Barlow Condensed"
    assert kit["typography"]["body_font"] == "Inter"
    assert kit["chevron_mark"]["asset"] is None
    assert kit["chevron_mark"]["placement"] is None
    assert (BRAND_DIR / kit["logo"]["primary"]).is_file()
    assert (BRAND_DIR / kit["logo"]["icon"]).is_file()
    assert (BRAND_DIR / "png" / "og-card.png").is_file()
    assert (STATIC_BRAND / "svg" / "inchquote-lockup-light.svg").is_file()
    assert (STATIC_BRAND / "icons" / "favicon.ico").is_file()
    # real tenants keep branding outside the repo
    assert not (DATA_DIR / "tenants" / "t001" / "branding.yaml").exists()
