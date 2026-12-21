"""Stage 4: render. Produce the quote PDF.

Branding is never stored in code. The caller passes the tenant's BrandProfile, loaded
from that tenant's branding config at render time. The rest of the pipeline is brand-free:
this is the only module that reads a BrandProfile.

The page follows the approved one-page quote: a full-width header band, a title row,
three party columns, project scope, a pricing table, a payment box, terms, and a
footer band. A long quote may continue onto a second page; the footer repeats.
"""

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

import yaml
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    Frame,
    HRFlowable,
    Image,
    NextPageTemplate,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

from stone_estimator.pipeline.disclosure import quartz_disclosure_note
from stone_estimator.pipeline.models import BrandProfile, BrandTerm, LineItem, Quote
from stone_estimator.pipeline.pricebook import tenant_dir
from stone_estimator.pipeline.pricing import piece_area_sq_ft, round_sq_ft

PAGE_W, PAGE_H = LETTER
LEFT = 0.58 * inch
RIGHT = 0.58 * inch
FOOTER_H = 32
BOTTOM = FOOTER_H + 12
CONTENT_W = PAGE_W - LEFT - RIGHT
GRAY = colors.HexColor("#4B5563")
RULE = colors.HexColor("#E6E8EC")
WHITE = colors.white


class RenderError(RuntimeError):
    """The quote can't be rendered (for example, it isn't approved)."""


@dataclass(frozen=True)
class _Faces:
    heading: str
    heading_italic: str
    body: str
    bold: str
    skew_tagline: bool


class _Skew(Flowable):
    """Lean a one-line paragraph so the tagline reads as italic without an oblique face."""

    def __init__(self, inner: Flowable, angle: float = 12) -> None:
        super().__init__()
        self.inner = inner
        self.angle = angle

    def wrap(self, awidth: float, aheight: float) -> tuple[float, float]:
        self.width, self.height = self.inner.wrap(awidth, aheight)
        return self.width, self.height

    def draw(self) -> None:
        self.canv.saveState()
        self.canv.skew(0, self.angle)
        self.inner.drawOn(self.canv, 0, 0)
        self.canv.restoreState()


class _Band(Flowable):
    """Full-bleed header: primary fill, accent rule, content inset to the page margins."""

    def __init__(self, inner: Flowable, fill: colors.Color, rule: colors.Color) -> None:
        super().__init__()
        self.inner = inner
        self.fill = fill
        self.rule = rule
        self.pad_top = 12
        self.pad_bottom = 10
        self.rule_h = 2.25

    def wrap(self, awidth: float, aheight: float) -> tuple[float, float]:
        self.width = awidth
        inner_w, inner_h = self.inner.wrap(CONTENT_W, aheight)
        self._inner_w = inner_w
        self._inner_h = inner_h
        self.height = inner_h + self.pad_top + self.pad_bottom + self.rule_h
        return awidth, self.height

    def draw(self) -> None:
        self.canv.saveState()
        self.canv.setFillColor(self.fill)
        self.canv.rect(-LEFT, 0, PAGE_W, self.height, fill=1, stroke=0)
        self.canv.setFillColor(self.rule)
        self.canv.rect(-LEFT, 0, PAGE_W, self.rule_h, fill=1, stroke=0)
        self.canv.restoreState()
        self.inner.drawOn(self.canv, 0, self.rule_h + self.pad_bottom)


def _normalize_font_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def _font_folders(brand_dir: Path | None) -> list[Path]:
    if brand_dir is None:
        return []
    return [folder for folder in (brand_dir / "brand", brand_dir) if folder.is_dir()]


def _explicit_font_file(brand_dir: Path | None, relative: str | None) -> Path | None:
    """Resolve a file named in the profile, relative to the brand folder."""
    if brand_dir is None or not relative:
        return None
    raw = Path(relative)
    if raw.is_absolute():
        return raw if raw.is_file() else None
    for folder in _font_folders(brand_dir):
        candidate = folder / raw
        if candidate.is_file():
            return candidate
    return None


def _font_file(brand_dir: Path | None, font_name: str | None) -> Path | None:
    """Match a static TTF/OTF by face name. Variable-font files are skipped."""
    if brand_dir is None or not font_name:
        return None
    needle = _normalize_font_name(font_name)
    if not needle:
        return None
    for folder in _font_folders(brand_dir):
        matches = [*folder.glob("*.ttf"), *folder.glob("*.otf"), *folder.glob("*.TTF")]
        for path in sorted(matches):
            if "variablefont" in _normalize_font_name(path.name):
                continue
            if needle in _normalize_font_name(path.stem):
                return path
    return None


def _italic_sibling(regular: Path | None) -> Path | None:
    """A static italic file beside the chosen face. Variable fonts are ignored."""
    if regular is None or not regular.is_file():
        return None
    stem = _normalize_font_name(regular.stem)
    base = stem.replace("regular", "").replace("bold", "")
    if not base:
        return None
    for path in sorted([*regular.parent.glob("*.ttf"), *regular.parent.glob("*.otf")]):
        norm = _normalize_font_name(path.name)
        if "variablefont" in norm or "italic" not in norm:
            continue
        if base in norm:
            return path
    return None


def _register_font_file(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        # ReportLab's font registry is process-wide. Key it by file content, not just the
        # name, so two tenants that both ship "Manrope-Regular.ttf" never share a face.
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        key = f"brand-{_normalize_font_name(path.name)[:40] or 'face'}-{digest}"
        if key not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(key, str(path)))
        pdfmetrics.getFont(key)
        return key
    except Exception:
        return None


def _brand_faces(brand: BrandProfile, brand_dir: Path | None) -> _Faces:
    """Heading, italic heading, body, and bold. Bold and italic are never oblique.

    Exact ``*_font_file`` paths win. Name matching is the fallback and ignores
    ``*VariableFont*`` files. ``<b>`` in paragraphs maps to the bold file.
    """
    heading_path = _explicit_font_file(brand_dir, brand.heading_font_file) or _font_file(
        brand_dir, brand.heading_font
    )
    body_path = _explicit_font_file(brand_dir, brand.body_font_file) or _font_file(
        brand_dir, brand.body_font
    )
    bold_path = _explicit_font_file(brand_dir, brand.body_bold_font_file) or heading_path
    heading = _register_font_file(heading_path) or "Helvetica"
    body = _register_font_file(body_path) or "Helvetica"
    bold = _register_font_file(bold_path) or "Helvetica-Bold"
    italic = _register_font_file(_italic_sibling(heading_path))
    if body == "Helvetica":
        bold = "Helvetica-Bold"
    else:
        pdfmetrics.registerFontFamily(body, normal=body, bold=bold, italic=body, boldItalic=bold)
    if italic and heading != "Helvetica":
        pdfmetrics.registerFontFamily(
            heading, normal=heading, bold=heading, italic=italic, boldItalic=italic
        )
        return _Faces(heading, italic, body, bold, skew_tagline=False)
    return _Faces(heading, heading, body, bold, skew_tagline=True)


def display_website(website: str | None) -> str | None:
    """Show a site without its scheme or a trailing slash."""
    if not website:
        return None
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", str(website).strip(), flags=re.I)
    text = text.rstrip("/")
    return text or None


def _channel(value: float) -> float:
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    red, green, blue = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * _channel(red) + 0.7152 * _channel(green) + 0.0722 * _channel(blue)


def _contrast(left: str, right: str) -> float:
    lighter = max(_luminance(left), _luminance(right))
    darker = min(_luminance(left), _luminance(right))
    return (lighter + 0.05) / (darker + 0.05)


def _mix(left: str, right: str, toward_right: float) -> str:
    def channel(hex_color: str, index: int) -> int:
        return int(hex_color.lstrip("#")[index : index + 2], 16)

    parts = []
    for index in (0, 2, 4):
        mixed = round(
            channel(left, index) * (1 - toward_right) + channel(right, index) * toward_right
        )
        parts.append(f"{mixed:02X}")
    return "#" + "".join(parts)


def _label_hex(accent: str, primary: str) -> str:
    """Accent for small type on white, darkened until the contrast is at least 4.5:1."""
    color = accent
    for _ in range(10):
        if _contrast(color, "#FFFFFF") >= 4.5:
            return color
        color = _mix(color, primary, 0.45)
    return primary


def _ink_hex(background: str, primary: str) -> str:
    """White on a dark band, otherwise the primary color."""
    if _contrast("#FFFFFF", background) >= 4.5:
        return "#FFFFFF"
    if _contrast(primary, background) >= 4.5:
        return primary
    return "#111827"


def _resolve_logo(logo_path: str | None, brand_dir: Path | None) -> Path | None:
    if not logo_path:
        return None
    raw = Path(logo_path)
    candidates = [raw] if raw.is_absolute() else []
    if brand_dir is not None and not raw.is_absolute():
        candidates.extend([brand_dir / raw, brand_dir / "brand" / raw.name])
    elif raw.is_absolute():
        candidates = [raw]
    for path in candidates:
        if path.is_file():
            return path
    return None


def brand_asset_problems(brand: BrandProfile, brand_dir: Path) -> list[str]:
    """Why this brand kit would render with a missing logo or a fallback font.

    Empty means every logo and font the profile asks for resolves to a file that loads.
    The renderer itself falls back to Helvetica quietly; importing a kit uses this to
    refuse one that would.
    """
    problems: list[str] = []
    wanted = (
        ("heading_font_file", brand.heading_font_file),
        ("body_font_file", brand.body_font_file),
        ("body_bold_font_file", brand.body_bold_font_file),
    )
    for label, name in wanted:
        if name and _explicit_font_file(brand_dir, name) is None:
            problems.append(f"{label} {name!r} is not in the brand folder")
    for label, name, file_name in (
        ("heading_font", brand.heading_font, brand.heading_font_file),
        ("body_font", brand.body_font, brand.body_font_file),
    ):
        if name and not file_name and _font_file(brand_dir, name) is None:
            problems.append(f"{label} {name!r} matches no static .ttf or .otf file")
    faces = {
        "heading": _explicit_font_file(brand_dir, brand.heading_font_file)
        or _font_file(brand_dir, brand.heading_font),
        "body": _explicit_font_file(brand_dir, brand.body_font_file)
        or _font_file(brand_dir, brand.body_font),
        "bold": _explicit_font_file(brand_dir, brand.body_bold_font_file),
    }
    for label, path in faces.items():
        if path is not None and _register_font_file(path) is None:
            problems.append(f"the {label} font file {path.name!r} could not be loaded")
    if brand.logo_path and _resolve_logo(brand.logo_path, brand_dir) is None:
        problems.append(f"logo_path {brand.logo_path!r} is not in the brand folder")
    return problems


def load_brand_profile(data_dir: Path, tenant_id: str) -> BrandProfile:
    path = tenant_dir(data_dir, tenant_id) / "branding.yaml"
    if not path.is_file():
        raise RenderError(f"no branding config for tenant {tenant_id!r}")
    return BrandProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _xml(value: str) -> str:
    """Escape text that ReportLab's Paragraph parser treats as markup."""
    return escape(value)


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


def _qty(value: float) -> str:
    return f"{int(value)}" if float(value).is_integer() else f"{value:g}"


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _percent(part: int, whole: int) -> str:
    if whole <= 0:
        return "0%"
    pct = (Decimal(part) * Decimal(100) / Decimal(whole)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    text = f"{pct:.2f}".rstrip("0").rstrip(".")
    return f"{text}%"


def _join(parts: list[str | None], sep: str = " · ") -> str:
    return sep.join(part for part in parts if part)


def _contacts(brand: BrandProfile) -> str:
    site = display_website(str(brand.website) if brand.website else None)
    return _join([brand.contact_phone, brand.contact_email, site])


def _stack(flowables: list[Flowable], width: float) -> Table:
    table = Table([[item] for item in flowables], colWidths=[width])
    table.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return table


def _scope_title(area: str, sq_ft: int, *, room: bool = True) -> str:
    name = " ".join(area.split()).upper()
    if room and "COUNTER" not in name and "SPLASH" not in name:
        name = f"{name} COUNTERTOPS"
    return f"{name} — {sq_ft} SQ FT"


def _scope_sections(quote: Quote) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """One block per area, plus job notes kept separate from any room."""
    groups: dict[str, list] = {}
    order: list[str] = []
    for piece in quote.request.pieces:
        if piece.area not in groups:
            order.append(piece.area)
            groups[piece.area] = []
        groups[piece.area].append(piece)
    notes = [line.strip() for line in (quote.request.notes or "").splitlines() if line.strip()]
    if not order:
        sq_ft = int(quote.sq_ft) if quote.sq_ft is not None else 0
        return [(_scope_title("Countertops", sq_ft, room=False), [])], notes
    sections: list[tuple[str, list[str]]] = []
    for area in order:
        pieces = groups[area]
        exact = sum(
            (piece_area_sq_ft(piece.length_in, piece.depth_in) for piece in pieces),
            Decimal(0),
        )
        bullets = [
            f"{piece.label} — {_num(piece.length_in)} in × {_num(piece.depth_in)} in"
            for piece in pieces
        ]
        sections.append((_scope_title(area, round_sq_ft(exact)), bullets))
    return sections, notes


def _placeholder_values(quote: Quote, brand: BrandProfile) -> dict[str, str]:
    total = quote.total_cents
    fee = quote.card_fee_cents or 0
    card_total = quote.card_total_cents if quote.card_total_cents is not None else total
    schedule = quote.payment_schedule
    deposit = schedule[0].amount_cents if schedule else 0
    balance = schedule[-1].amount_cents if len(schedule) > 1 else 0
    valid = f"{quote.valid_through:%B %d, %Y}" if quote.valid_through else "the date of this quote"
    return {
        "card_fee_pct": _percent(fee, total) if quote.card_fee_cents is not None else "0%",
        "card_fee": money(fee),
        "card_total": money(card_total),
        "cash_total": money(total),
        "total": money(total),
        "standard_total": money(total),
        "deposit": money(deposit),
        "deposit_pct": _percent(deposit, total) if schedule else "0%",
        "balance": money(balance),
        "balance_pct": _percent(balance, total) if len(schedule) > 1 else "0%",
        "company_name": brand.company_name,
        "legal_name": brand.legal_name or "",
        "phone": brand.contact_phone or "",
        "email": brand.contact_email or "",
        "website": display_website(str(brand.website) if brand.website else None) or "",
        "valid_through": valid,
    }


def _fill(template: str, values: dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        return values.get(match.group(1), match.group(0))

    return re.sub(r"\{([A-Za-z0-9_]+)\}", repl, template)


def _payment_term(quote: Quote) -> BrandTerm:
    """Deposit bullet in words. Amounts sit in parentheses after each percent."""
    title = "Deposit & payment."
    schedule = quote.payment_schedule
    total = quote.total_cents
    if not schedule:
        return BrandTerm(title=title, body=f"Total due {money(total)}.")
    if len(schedule) == 1:
        amount = schedule[0].amount_cents
        pct = _percent(amount, total)
        body = f"{pct} ({money(amount)}) is due on installation day, once installation is complete."
        return BrandTerm(title=title, body=body)
    deposit = schedule[0].amount_cents
    balance = schedule[-1].amount_cents
    body = (
        f"{_percent(deposit, total)} deposit ({money(deposit)}) due on acceptance; "
        f"the remaining {_percent(balance, total)} ({money(balance)}) is due on "
        "installation day, once installation is complete."
    )
    return BrandTerm(title=title, body=body)


def _styles(faces: _Faces, primary: colors.Color, accent: colors.Color, label: colors.Color):
    body = ParagraphStyle(
        "q-body",
        fontName=faces.body,
        fontSize=9,
        leading=12,
        textColor=primary,
        alignment=TA_LEFT,
    )
    return {
        "body": body,
        "right": ParagraphStyle("q-right", parent=body, alignment=TA_RIGHT),
        "title": ParagraphStyle(
            "q-title",
            fontName=faces.heading,
            fontSize=20,
            leading=23,
            textColor=primary,
        ),
        "meta": ParagraphStyle(
            "q-meta",
            parent=body,
            alignment=TA_RIGHT,
            fontSize=9,
            leading=12,
            textColor=primary,
        ),
        "label": ParagraphStyle(
            "q-label",
            fontName=faces.bold,
            fontSize=8,
            leading=10,
            textColor=label,
            charSpace=1,
        ),
        "scope": ParagraphStyle(
            "q-scope",
            fontName=faces.bold,
            fontSize=8,
            leading=11,
            textColor=label,
            charSpace=1,
            spaceBefore=0,
            spaceAfter=2,
        ),
        "bullet": ParagraphStyle(
            "q-bullet",
            parent=body,
            fontSize=9,
            leading=12,
            leftIndent=8,
            bulletIndent=0,
            textColor=primary,
        ),
        "section": ParagraphStyle(
            "q-section",
            fontName=faces.heading,
            fontSize=14,
            leading=17,
            textColor=primary,
            spaceBefore=9,
            spaceAfter=1,
        ),
        "note": ParagraphStyle(
            "q-note",
            fontName=faces.body,
            fontSize=8,
            leading=10,
            textColor=GRAY,
        ),
        "th": ParagraphStyle(
            "q-th",
            fontName=faces.bold,
            fontSize=8,
            leading=10,
            textColor=WHITE,
            charSpace=1,
        ),
        "th-right": ParagraphStyle(
            "q-th-right",
            fontName=faces.bold,
            fontSize=8,
            leading=10,
            textColor=WHITE,
            alignment=TA_RIGHT,
            charSpace=1,
        ),
        "total": ParagraphStyle(
            "q-total",
            fontName=faces.heading,
            fontSize=13,
            leading=16,
            textColor=WHITE,
        ),
        "total-amt": ParagraphStyle(
            "q-total-amt",
            fontName=faces.bold,
            fontSize=12,
            leading=16,
            textColor=WHITE,
            alignment=TA_RIGHT,
        ),
        "contact": ParagraphStyle(
            "q-contact",
            fontName=faces.body,
            fontSize=8,
            leading=11,
            textColor=WHITE,
            alignment=TA_RIGHT,
        ),
        "pay-head": ParagraphStyle(
            "q-pay-head",
            fontName=faces.bold,
            fontSize=8,
            leading=10,
            textColor=WHITE,
            charSpace=1,
        ),
        "term": ParagraphStyle(
            "q-term",
            parent=body,
            fontSize=9,
            leading=12,
            leftIndent=2,
            spaceBefore=1,
        ),
        "project": ParagraphStyle(
            "q-project",
            parent=body,
            fontSize=8,
            leading=11,
            textColor=primary,
        ),
    }


def _tracked_width(text: str, font: str, size: float, tracking: float) -> float:
    if not text:
        return 0
    widths = [pdfmetrics.stringWidth(ch, font, size) for ch in text]
    return sum(widths) + tracking * max(len(text) - 1, 0)


def _tagline_size(
    text: str, font: str, width: float, *, max_size: float = 11, min_size: float = 9
) -> float:
    """Largest size that fits on one line, not smaller than ``min_size``."""
    size = max_size
    while size > min_size and pdfmetrics.stringWidth(text, font, size) > width:
        size -= 0.25
    return max(min_size, size)


class _Wordmark(Flowable):
    """Large heading line, with the subtitle centered under it in tracked caps."""

    def __init__(
        self, line1: str, line2: str | None, heading: str, body: str, accent, size: float = 23
    ) -> None:
        super().__init__()
        self.line1 = line1
        self.line2 = line2 or ""
        self.heading = heading
        self.body = body
        self.accent = accent
        self.size = size
        self.sub_size = 7
        self.tracking = 3

    def wrap(self, awidth: float, aheight: float) -> tuple[float, float]:
        self.width = awidth
        self._word_w = pdfmetrics.stringWidth(self.line1, self.heading, self.size)
        tracking = self.tracking
        if self.line2:
            while (
                tracking > 0.4
                and _tracked_width(self.line2, self.body, self.sub_size, tracking) > awidth
            ):
                tracking -= 0.25
        self._tracking = tracking
        self._sub = None
        self._sub_w = 0
        self._sub_h = 0
        if self.line2:
            style = ParagraphStyle(
                "q-word-sub",
                fontName=self.body,
                fontSize=self.sub_size,
                leading=self.sub_size + 2,
                textColor=self.accent,
                alignment=TA_CENTER,
                charSpace=tracking,
            )
            tracked = _tracked_width(self.line2, self.body, self.sub_size, tracking)
            self._sub_w = min(max(self._word_w, tracked), awidth)
            self._sub = Paragraph(_xml(self.line2), style)
            _, self._sub_h = self._sub.wrap(self._sub_w, aheight)
        self.height = self.size + (self._sub_h + 3 if self._sub else 2)
        return awidth, self.height

    def draw(self) -> None:
        self.canv.setFillColor(WHITE)
        self.canv.setFont(self.heading, self.size)
        self.canv.drawString(0, self.height - self.size, self.line1)
        if self._sub is None:
            return
        x = (self._word_w - self._sub_w) / 2
        if x < 0:
            x = 0
        self._sub.drawOn(self.canv, x, 0)


def _fit_tagline(text: str, font: str, color, width: float) -> Paragraph:
    size = _tagline_size(text, font, width)
    style = ParagraphStyle(
        "q-tagline-fit",
        fontName=font,
        fontSize=size,
        leading=size + 2,
        textColor=color,
        alignment=TA_RIGHT,
    )
    return Paragraph(_xml(text), style)


def _header_columns(
    word: str, tagline: str | None, contact: str | None, heading: str, tag_font: str, body_font: str
) -> tuple[float, float, float]:
    """Wordmark size and column widths. The tagline keeps enough room to stay one line."""
    logo_w = 0.5 * inch
    rest = CONTENT_W - logo_w
    gap = 12
    size = 23
    word_w = pdfmetrics.stringWidth(word, heading, size)
    tag_w = pdfmetrics.stringWidth(tagline, tag_font, 9) + 4 if tagline else 0
    contact_w = pdfmetrics.stringWidth(contact, body_font, 8) if contact else 0
    word_22 = pdfmetrics.stringWidth(word, heading, 22)
    room = max(rest - word_22 - gap, 1.4 * inch)
    if contact_w > room:
        contact_w = room
    right_need = max(tag_w, contact_w, 1.6 * inch)
    if word_w + gap + right_need > rest:
        size = 22
        word_w = pdfmetrics.stringWidth(word, heading, size)
    if word_w + gap + right_need <= rest:
        right_w = right_need
        left_w = rest - right_w
    else:
        left_w = min(word_w + 2, rest * 0.62)
        right_w = rest - left_w
    return size, left_w, right_w


def _header(brand: BrandProfile, faces: _Faces, styles: dict, primary, accent, logo: Path | None):
    word = (brand.wordmark or brand.company_name).upper()
    sub = brand.wordmark_sub.upper() if brand.wordmark_sub else None
    contact = _contacts(brand)
    size, left_w, right_w = _header_columns(
        word, brand.tagline, contact, faces.heading, faces.heading_italic, faces.body
    )
    logo_w = 0.5 * inch if logo is not None else 0
    if logo is None:
        extra = 0.5 * inch
        left_w += extra * 0.62
        right_w += extra * 0.38
    left: list[Flowable] = [_Wordmark(word, sub, faces.heading, faces.body, accent, size)]
    right: list[Flowable] = []
    if brand.tagline:
        tagline = _fit_tagline(brand.tagline, faces.heading_italic, accent, right_w)
        right.append(_Skew(tagline) if faces.skew_tagline else tagline)
    if contact:
        contact_size = _tagline_size(contact, faces.body, right_w, max_size=8, min_size=7)
        contact_style = ParagraphStyle(
            "q-contact-fit",
            parent=styles["contact"],
            fontSize=contact_size,
            leading=contact_size + 2,
        )
        right.append(Paragraph(_xml(contact), contact_style))
    cells: list = []
    widths: list[float] = []
    if logo is not None:
        cells.append(Image(str(logo), width=0.42 * inch, height=0.42 * inch, kind="proportional"))
        widths.append(logo_w)
    cells.append(_stack(left, left_w))
    cells.append(_stack(right, right_w) if right else "")
    widths.extend([left_w, right_w])
    table = Table([cells], colWidths=widths)
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ("ALIGN", (-1, 0), (-1, 0), "RIGHT"),
            ]
        )
    )
    return _Band(table, primary, accent)


def _section_heading(text: str, styles: dict, accent: colors.Color) -> list[Flowable]:
    return [
        Paragraph(_xml(text), styles["section"]),
        HRFlowable(width="100%", thickness=0.7, color=accent, spaceBefore=1, spaceAfter=6),
    ]


def _party_columns(quote: Quote, brand: BrandProfile, styles: dict) -> Table:
    req = quote.request
    prepared = [req.customer.name]
    if req.customer.company:
        prepared.append(req.customer.company)
    reach = _join([req.customer.email, req.customer.phone])
    if reach:
        prepared.append(reach)
    if req.project_name:
        prepared.append(req.project_name)
    if req.project_address:
        prepared.append(req.project_address)
    material_name = quote.material_name or req.material_name
    material = [material_name, req.thickness]
    by = [brand.company_name]
    shop = _join([brand.contact_phone, brand.contact_email])
    if shop:
        by.append(shop)
    columns = [
        ("PREPARED FOR", prepared, None),
        ("MATERIAL", material, quote.material_note),
        ("PREPARED BY", by, None),
    ]
    cells = []
    for label, lines, note in columns:
        body = Paragraph("<br/>".join(_xml(line) for line in lines), styles["body"])
        bits = [Paragraph(label, styles["label"]), body]
        if note:
            bits.append(Paragraph(_xml(note), styles["note"]))
        cells.append(bits)
    width = CONTENT_W / 3
    table = Table([cells], colWidths=[width, width, width])
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (0, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (1, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    return table


def _line_description(line: LineItem, quote: Quote, faces: _Faces) -> Paragraph:
    style_name = faces.body
    text = _xml(line.description)
    note = ""
    if line.kind == "material" and quote.material_note:
        note = quote.material_note
    elif line.kind == "promo":
        return Paragraph(
            f"<font name='{style_name}' size='8' color='#4B5563'>{text}</font>",
            ParagraphStyle("promo", fontName=style_name, fontSize=8, leading=10, textColor=GRAY),
        )
    if note:
        text += f"<br/><font name='{style_name}' size='8' color='#4B5563'>{_xml(note)}</font>"
    return Paragraph(text, ParagraphStyle("desc", fontName=style_name, fontSize=9, leading=12))


def _pricing_table(
    quote: Quote, faces: _Faces, styles: dict, primary: colors.Color
) -> list[Flowable]:
    shown = [line for line in quote.line_items if line.shown_on_quote]
    header = [
        Paragraph("DESCRIPTION", styles["th"]),
        Paragraph("QTY", styles["th-right"]),
        Paragraph("RATE", styles["th-right"]),
        Paragraph("AMOUNT", styles["th-right"]),
    ]
    rows: list[list] = [header]
    for line in shown:
        if line.kind == "promo":
            rows.append(
                [
                    _line_description(line, quote, faces),
                    "",
                    "",
                    Paragraph(money(line.amount_cents), styles["right"]),
                ]
            )
            continue
        unit = "" if line.unit == "each" else f" {line.unit}"
        rows.append(
            [
                _line_description(line, quote, faces),
                Paragraph(f"{_qty(line.qty)}{unit}", styles["right"]),
                Paragraph(money(line.rate_cents), styles["right"]),
                Paragraph(money(line.amount_cents), styles["right"]),
            ]
        )
    subtotal_at = len(rows)
    rows.append(
        [
            Paragraph("<b>Subtotal</b>", styles["body"]),
            "",
            "",
            Paragraph(f"<b>{money(quote.subtotal_cents)}</b>", styles["right"]),
        ]
    )
    if quote.tax_cents:
        tax = "Sales tax"
        if quote.tax_note:
            tax += (
                f"<br/><font name='{faces.body}' size='8' color='#4B5563'>"
                f"{_xml(quote.tax_note)}</font>"
            )
        rows.append(
            [
                Paragraph(tax, styles["body"]),
                "",
                "",
                Paragraph(money(quote.tax_cents), styles["right"]),
            ]
        )
    widths = [CONTENT_W * 0.54, CONTENT_W * 0.14, CONTENT_W * 0.16, CONTENT_W * 0.16]
    table = Table(rows, colWidths=widths, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), primary),
        ("TEXTCOLOR", (0, 0), (-1, 0), WHITE),
        ("FONTNAME", (0, 1), (-1, -1), faces.body),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, 0), 5),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 1), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 3),
        ("LINEBELOW", (0, 1), (-1, subtotal_at - 1), 0.3, RULE),
        ("LINEABOVE", (0, subtotal_at), (-1, subtotal_at), 0.6, primary),
    ]
    table.setStyle(TableStyle(style))
    amount = Paragraph(money(quote.total_cents), styles["total-amt"])
    total = Table(
        [[Paragraph("Total", styles["total"]), amount]],
        colWidths=[CONTENT_W * 0.62, CONTENT_W * 0.38],
    )
    total.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), primary),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (0, 0), 8),
                ("RIGHTPADDING", (-1, 0), (-1, 0), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return [table, total]


def _payment_box(
    quote: Quote, brand: BrandProfile, faces: _Faces, styles: dict, accent: colors.Color
) -> Table:
    ink = colors.HexColor(_ink_hex(brand.accent_color, brand.primary_color))
    head_style = ParagraphStyle("pay-ink", parent=styles["pay-head"], textColor=ink)

    def detail(label: str, note: str | None) -> Paragraph:
        if not note:
            return Paragraph(_xml(label), styles["body"])
        return Paragraph(f"{_xml(label)} {_xml(note)}", styles["body"])

    fee = quote.card_fee_cents
    card = quote.card_total_cents
    if fee is not None and card is not None:
        pct = _percent(fee, quote.total_cents)
        card_note = f"Total {money(quote.total_cents)} + {pct} card processing fee {money(fee)}"
        card_amount = money(card)
    else:
        card_note = None
        card_amount = money(quote.total_cents)
    rows = [
        [Paragraph("PAYMENT OPTIONS", head_style), ""],
        [
            Paragraph("Standard total", styles["body"]),
            Paragraph(money(quote.total_cents), styles["right"]),
        ],
        [detail("Credit card", card_note), Paragraph(card_amount, styles["right"])],
        [
            detail("Cash or Zelle", brand.cash_note),
            Paragraph(money(quote.total_cents), styles["right"]),
        ],
    ]
    table = Table(rows, colWidths=[CONTENT_W * 0.72, CONTENT_W * 0.28])
    table.setStyle(
        TableStyle(
            [
                ("SPAN", (0, 0), (-1, 0)),
                ("BACKGROUND", (0, 0), (-1, 0), accent),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (1, 1), (1, -1), "RIGHT"),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, 0), 5),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
                ("TOPPADDING", (0, 1), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
                ("LINEBELOW", (0, 1), (-1, -2), 0.3, RULE),
                ("BOX", (0, 0), (-1, -1), 0.6, accent),
                ("FONTNAME", (1, 1), (1, -1), faces.bold),
            ]
        )
    )
    return table


def _terms_block(quote: Quote, brand: BrandProfile, styles: dict) -> list[Flowable]:
    values = _placeholder_values(quote, brand)
    bullets = [
        Paragraph(f"• <b>{_xml(term.title)}</b>  {_xml(_fill(term.body, values))}", styles["term"])
        for term in [*brand.terms, _payment_term(quote)]
    ]
    return bullets


def _draw_footer(canvas, quote: Quote, brand: BrandProfile, faces: _Faces, primary, accent) -> None:
    canvas.saveState()
    canvas.setFillColor(primary)
    canvas.rect(0, 0, PAGE_W, FOOTER_H, fill=1, stroke=0)
    canvas.setFont(faces.body, 8)
    y = 12
    x = LEFT
    contact = _contacts(brand)
    contact_w = canvas.stringWidth(contact, faces.body, 8) if contact else 0
    max_left = PAGE_W - LEFT - RIGHT - contact_w - (14 if contact else 0)
    if brand.closing_text:
        canvas.setFillColor(WHITE)
        canvas.drawString(x, y, brand.closing_text[:180])
    else:
        legal = brand.legal_name
        if legal:
            prefix = f"{legal} dba "
            canvas.setFillColor(WHITE)
            canvas.drawString(x, y, prefix)
            x += canvas.stringWidth(prefix, faces.body, 8)
        canvas.setFillColor(accent)
        name = brand.company_name
        if canvas.stringWidth(name, faces.body, 8) > max(40, max_left - (x - LEFT)):
            canvas.setFont(faces.body, 7)
        canvas.drawString(x, y, name)
    if contact:
        canvas.setFillColor(WHITE)
        canvas.setFont(faces.body, 8)
        canvas.drawRightString(PAGE_W - RIGHT, y, contact)
    if not quote.approved:
        canvas.setFont("Helvetica-Bold", 60)
        canvas.setFillColor(colors.Color(0.8, 0.1, 0.1, alpha=0.12))
        canvas.translate(PAGE_W / 2, PAGE_H / 2)
        canvas.rotate(35)
        canvas.drawCentredString(0, 0, "DRAFT")
    canvas.restoreState()


def render_quote_pdf(
    quote: Quote,
    brand: BrandProfile,
    allow_draft: bool = False,
    brand_dir: Path | None = None,
) -> bytes:
    """Render a quote to PDF bytes using the tenant's BrandProfile.

    Refuses an unapproved quote unless ``allow_draft`` is set, in which case the page is
    marked DRAFT. Internal cost build-up is never rendered.

    ``brand_dir`` is the tenant directory that holds ``branding.yaml``. Fonts and
    the logo are read from ``brand_dir/brand`` when the profile names them. A missing
    or unloadable font falls back to Helvetica and Helvetica-Bold, never an oblique
    face. Nothing about a real shop is hardcoded.
    """
    if not quote.approved and not allow_draft:
        raise RenderError("quote is not approved")

    primary = colors.HexColor(brand.primary_color)
    accent = colors.HexColor(brand.accent_color)
    label = colors.HexColor(_label_hex(brand.accent_color, brand.primary_color))
    faces = _brand_faces(brand, brand_dir)
    styles = _styles(faces, primary, accent, label)
    logo = _resolve_logo(brand.logo_path, brand_dir)

    number = quote.quote_number or "(unassigned)"
    if quote.quote_number and not str(quote.quote_number).startswith(brand.quote_number_prefix):
        number = f"{brand.quote_number_prefix}-{quote.quote_number}"
    quote_day = quote.request.quote_date or date.today()
    title = "Countertop Quote" + (" — DRAFT" if not quote.approved else "")

    story: list[Flowable] = [NextPageTemplate("Later")]
    story.append(_header(brand, faces, styles, primary, accent, logo))
    meta = Table(
        [
            [
                Paragraph(title, styles["title"]),
                Paragraph(
                    f"<b>Quote No.</b>  {_xml(number)}<br/><b>Date</b>  {quote_day:%B %d, %Y}",
                    styles["meta"],
                ),
            ]
        ],
        colWidths=[CONTENT_W * 0.58, CONTENT_W * 0.42],
    )
    meta.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    story.append(meta)
    story.append(HRFlowable(width="100%", thickness=0.7, color=accent, spaceBefore=2, spaceAfter=6))
    story.append(_party_columns(quote, brand, styles))

    story.extend(_section_heading("Project Scope", styles, accent))
    sections, notes = _scope_sections(quote)
    if len(sections) == 1:
        story.append(_scope_table([sections[0]], styles, CONTENT_W))
    else:
        pairs = [sections[i : i + 2] for i in range(0, len(sections), 2)]
        for pair in pairs:
            story.append(_scope_table(pair, styles, CONTENT_W))
    for note in notes:
        story.append(Paragraph(f"• {_xml(note)}", styles["bullet"]))

    story.extend(_section_heading("Pricing", styles, accent))
    story.extend(_pricing_table(quote, faces, styles, primary))
    story.append(Spacer(1, 8))
    story.append(_payment_box(quote, brand, faces, styles, accent))
    disclosure = quartz_disclosure_note(quote)
    if disclosure:
        story.append(Spacer(1, 8))
        story.append(Paragraph(_xml(disclosure), styles["note"]))
    story.extend(_section_heading("Terms", styles, accent))
    story.extend(_terms_block(quote, brand, styles))
    if quote.valid_through:
        story.append(
            Paragraph(f"Valid through {quote.valid_through:%B %d, %Y}.", styles["project"])
        )

    def _page(canvas, _doc) -> None:
        _draw_footer(canvas, quote, brand, faces, primary, accent)

    buf = BytesIO()
    doc = BaseDocTemplate(
        buf,
        pagesize=LETTER,
        title=f"Quote {quote.quote_number or ''}".strip(),
        author=brand.company_name,
        leftMargin=LEFT,
        rightMargin=RIGHT,
        topMargin=0,
        bottomMargin=BOTTOM,
    )
    pad = dict(leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0, showBoundary=0)
    first = Frame(LEFT, BOTTOM, CONTENT_W, PAGE_H - BOTTOM, id="first", **pad)
    later = Frame(LEFT, BOTTOM, CONTENT_W, PAGE_H - BOTTOM - 28, id="later", **pad)
    doc.addPageTemplates(
        [
            PageTemplate(id="First", frames=[first], onPage=_page),
            PageTemplate(id="Later", frames=[later], onPage=_page),
        ]
    )
    doc.build(story)
    return buf.getvalue()


def _scope_table(sections: list[tuple[str, list[str]]], styles: dict, width: float) -> Table:
    columns = max(len(sections), 1)
    col_w = width / columns

    def block(title: str, bullets: list[str]) -> Table:
        flows: list[Flowable] = [Paragraph(_xml(title), styles["scope"])]
        for bullet in bullets:
            flows.append(Paragraph(f"• {_xml(bullet)}", styles["bullet"]))
        return _stack(flows, col_w - 8)

    row = [block(title, bullets) for title, bullets in sections]
    while len(row) < columns:
        row.append("")
    table = Table([row], colWidths=[col_w] * columns)
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (0, -1), 0),
                ("LEFTPADDING", (1, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return table
