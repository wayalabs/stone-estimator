"""Titles and chrome stay inside the viewport on phone and desktop widths."""

from pathlib import Path

from tests.conftest import REPO_ROOT

CSS = (REPO_ROOT / "src" / "stone_estimator" / "web" / "static" / "app.css").read_text(
    encoding="utf-8"
)


def test_css_keeps_titles_inside_the_frame() -> None:
    assert "box-sizing: border-box" in CSS
    assert "overflow-wrap: anywhere" in CSS
    assert "word-break: break-word" in CSS
    assert "min-width: 0" in CSS
    assert "clamp(" in CSS
    assert "h1 { font-size: clamp(" in CSS
    assert "h2 { font-size: clamp(" in CSS
    assert "overflow-x: clip" in CSS
    assert ".hero" in CSS
    assert ".quote-card" in CSS


def test_templates_do_not_use_fixed_wide_titles() -> None:
    templates = Path(REPO_ROOT / "src" / "stone_estimator" / "web" / "templates")
    for path in templates.glob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert "white-space: nowrap" not in text
        assert "width: 100vw" not in text
