"""
Document service v2 — builds .docx sell sheets programmatically using python-docx.

Layouts:
  - single_producer: centred producer name + logo + paragraph profile, wines sorted by color,
                     dynamic spacing when few wines, contact + logo at bottom-left
  - multi_producer:  "Featured Selections" at top, wines sorted by color (producer on each line),
                     contact + logo at bottom-left
  - wine_event:      logo + title at top, grid table (Producer|Wine|Vintage|Region|Price|Qty),
                     contact + logo at bottom
  - btg_proposal:    by-the-glass proposal with pour cost analysis
  - seasonal:        themed/seasonal selection with header
  - competitive:     comparison sheet (uses multi_producer layout with fit annotations)
  - portfolio_overview: full portfolio one-pager

v2 additions:
  - Outlet context subtitle on sell sheets when an outlet is specified
  - Fit annotations (high/low emphasis) when outlet analysis was performed
  - BTG proposal layout with pour cost math
  - Accepts outlet_profile parameter

Wine sort order: Red → White → Rosé → Sparkling
"""

import logging
from io import BytesIO

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from agents.tasting_notes_agent import FALLBACK_NOTE
from services.logo_service import get_distributor_logo_path, get_or_fetch_producer_logo

logger = logging.getLogger(__name__)

# ── Typography constants ──────────────────────────────────────────────────────
FONT_BODY = "Garamond"
FONT_HEAD = "Garamond"

COLOR_DARK   = RGBColor(0x1A, 0x1A, 0x1A)  # near-black
COLOR_ACCENT = RGBColor(0x7B, 0x2D, 0x2D)  # deep burgundy
COLOR_MUTED  = RGBColor(0x66, 0x66, 0x66)  # medium grey

LOGO_WIDTH_DIST = Inches(0.5)   # compact bottom-left logo
LOGO_WIDTH_PROD = Inches(1.0)
PAGE_WIDTH      = Inches(8.5)
MARGIN_H        = Inches(0.75)  # left/right margins
MARGIN_V        = Inches(0.5)   # top/bottom margins — tight to fit one page

# Minimum body font size: 11pt — nothing in the document goes below this
MIN_PT = 11

# Wine color sort order: red=0, white=1, rosé=2, sparkling=3, unknown=99
_COLOR_ORDER = {"red": 0, "white": 1, "rosé": 2, "rose": 2, "sparkling": 3}


# ── Public entry point ────────────────────────────────────────────────────────

def build_sell_sheet(
    wines: list[dict],
    sheet_type: str,
    tenant: dict,
    rep: dict,
    producer_profile: dict | None = None,
    outlet_profile: dict | None = None,
) -> BytesIO:
    """
    Build a sell sheet document and return it as a BytesIO buffer.

    Args:
        wines:            enriched wine records (each has tasting_note and critic_scores added)
        sheet_type:       "single_producer" | "multi_producer" | "wine_event" |
                         "btg_proposal" | "seasonal" | "competitive" | "portfolio_overview"
        tenant:           tenant config dict (name, logo_filename, …)
        rep:              rep config dict (name, title, phone, email, website)
        producer_profile: optional {"paragraph": "..."} for single-producer sheets
        outlet_profile:   optional outlet research dict (from outlet_research_agent)
    """
    doc = _new_document()

    if sheet_type == "single_producer":
        _build_single_producer(doc, wines, tenant, rep,
                               producer_profile=producer_profile,
                               outlet_profile=outlet_profile)
    elif sheet_type == "wine_event":
        _build_wine_event(doc, wines, tenant, rep)
    elif sheet_type == "btg_proposal":
        _build_btg_proposal(doc, wines, tenant, rep, outlet_profile=outlet_profile)
    elif sheet_type in ("seasonal", "competitive", "portfolio_overview"):
        # These use a variant of multi_producer with themed headers
        _build_themed_sheet(doc, wines, tenant, rep, sheet_type,
                           outlet_profile=outlet_profile)
    else:
        _build_multi_producer(doc, wines, tenant, rep, outlet_profile=outlet_profile)

    _add_contact_footer(doc, tenant, rep)

    buf = BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf


# ── Document initialisation ───────────────────────────────────────────────────

def _new_document() -> Document:
    doc = Document()

    for section in doc.sections:
        section.top_margin    = MARGIN_V
        section.bottom_margin = MARGIN_V
        section.left_margin   = MARGIN_H
        section.right_margin  = MARGIN_H

    # DocumentTitle — used for producer name (single) or "Featured Selections" (multi)
    _add_style(doc, "DocumentTitle", FONT_HEAD, 20, bold=True,  color=COLOR_DARK)
    # WineLine — one-line wine header: producer · wine · varietal · appellation · vintage
    _add_style(doc, "WineLine",      FONT_HEAD, 12, bold=True,  color=COLOR_DARK)
    # TastingNote — 11pt, no italics
    _add_style(doc, "TastingNote",   FONT_BODY, MIN_PT, bold=False, italic=False, color=COLOR_DARK)
    # CriticScores
    _add_style(doc, "CriticScores",  FONT_BODY, MIN_PT, bold=True,  color=COLOR_ACCENT)
    # PriceInfo
    _add_style(doc, "PriceInfo",     FONT_BODY, MIN_PT, bold=True,  color=COLOR_DARK)
    # ContactInfo — rep details at bottom
    _add_style(doc, "ContactInfo",   FONT_BODY, MIN_PT, bold=False, color=COLOR_MUTED)
    # ProducerProfile — grey paragraph describing the producer
    _add_style(doc, "ProducerProfile", FONT_BODY, MIN_PT, bold=False, italic=True, color=COLOR_MUTED)

    return doc


def _add_style(
    doc,
    name: str,
    font_name: str,
    size: int,
    bold: bool = False,
    italic: bool = False,
    color: RGBColor = None,
) -> None:
    styles = doc.styles
    try:
        style = styles.add_style(name, 1)   # 1 = WD_STYLE_TYPE.PARAGRAPH
    except ValueError:
        style = styles[name]                 # already exists

    font = style.font
    font.name   = font_name
    font.size   = Pt(size)
    font.bold   = bold
    font.italic = italic
    if color:
        font.color.rgb = color

    style.paragraph_format.space_before = Pt(1)
    style.paragraph_format.space_after  = Pt(1)


# ── Producer profile helper ──────────────────────────────────────────────────

def _add_producer_profile(doc: Document, profile: dict) -> None:
    """Render a fact-checked paragraph describing the producer."""
    text = profile.get("paragraph", "")
    # Backward compat: if old bullet format, join into paragraph
    if not text and profile.get("bullets"):
        text = " ".join(profile["bullets"])
    if text:
        p = doc.add_paragraph(text, style="ProducerProfile")
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER


# ── Single-producer layout ────────────────────────────────────────────────────

def _build_single_producer(
    doc: Document,
    wines: list[dict],
    tenant: dict,
    rep: dict,
    producer_profile: dict | None = None,
    outlet_profile: dict | None = None,
) -> None:
    """Top = centred producer name + logo + profile paragraph. Wines sorted by color.
    Dynamic spacing added when few wines to spread content across the page."""
    producer_name = wines[0].get("producer_name", "") if wines else ""
    producer_domain = wines[0].get("producer_domain", "") if wines else ""
    wine_count = len(wines)

    # Dynamic spacing — more breathing room when fewer wines
    if wine_count <= 3:
        section_gap = Pt(18)
        wine_gap = Pt(10)
    elif wine_count <= 6:
        section_gap = Pt(12)
        wine_gap = Pt(6)
    else:
        section_gap = Pt(4)
        wine_gap = Pt(2)

    # Producer name — centred
    p = doc.add_paragraph(producer_name.upper(), style="DocumentTitle")
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = section_gap

    # Producer logo — centred
    logo_path = get_or_fetch_producer_logo(producer_name, producer_domain or None)
    if logo_path:
        p_logo = doc.add_paragraph()
        p_logo.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_logo.paragraph_format.space_before = Pt(0)
        p_logo.paragraph_format.space_after  = section_gap
        p_logo.add_run().add_picture(logo_path, width=LOGO_WIDTH_PROD)

    # Outlet subtitle (if researched)
    if outlet_profile and outlet_profile.get("outlet_name"):
        outlet_name = outlet_profile["outlet_name"]
        p_outlet = doc.add_paragraph(f"Curated for {outlet_name}", style="ProducerProfile")
        p_outlet.alignment = WD_ALIGN_PARAGRAPH.CENTER

    # Producer profile — fact-checked paragraph or unverified fallback
    has_profile = producer_profile and (
        producer_profile.get("paragraph") or producer_profile.get("bullets")
    )
    if has_profile:
        _add_producer_profile(doc, producer_profile)
    elif producer_profile and producer_profile.get("status") == "unverified":
        p_unverified = doc.add_paragraph(
            "No confirmed producer information available.",
            style="ProducerProfile",
        )
        p_unverified.alignment = WD_ALIGN_PARAGRAPH.CENTER

    _add_rule(doc)

    sorted_wines = _sort_by_color(wines)
    for i, wine in enumerate(sorted_wines):
        _add_wine_block(doc, wine, include_producer=False, spacing=wine_gap)
        if i < len(sorted_wines) - 1:
            _add_light_rule(doc)


# ── Multi-producer layout ─────────────────────────────────────────────────────

def _build_multi_producer(doc: Document, wines: list[dict], tenant: dict, rep: dict,
                          outlet_profile: dict | None = None) -> None:
    """Top = 'Featured Selections'. Wines sorted by color; producer name on each line."""
    p = doc.add_paragraph("Featured Selections", style="DocumentTitle")
    p.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Add outlet subtitle if we have outlet context
    if outlet_profile and outlet_profile.get("outlet_name"):
        outlet_name = outlet_profile["outlet_name"]
        outlet_type = (outlet_profile.get("outlet_type") or "").replace("_", " ").title()
        subtitle_text = f"Curated for {outlet_name}"
        if outlet_type and outlet_type.lower() != "unknown":
            subtitle_text += f"  —  {outlet_type}"
        p_sub = doc.add_paragraph(subtitle_text, style="ProducerProfile")
        p_sub.alignment = WD_ALIGN_PARAGRAPH.LEFT

    _add_rule(doc)

    sorted_wines = _sort_by_color(wines)
    for i, wine in enumerate(sorted_wines):
        _add_wine_block(doc, wine, include_producer=True)
        if i < len(sorted_wines) - 1:
            _add_light_rule(doc)


# ── Wine event layout ─────────────────────────────────────────────────────────

def _build_wine_event(doc: Document, wines: list[dict], tenant: dict, rep: dict) -> None:
    """
    Grid-style event order sheet:
      - Tenant logo centred at top
      - Title: "Wine Event Order Sheet"
      - Horizontal rule
      - Table: Producer | Wine | Vintage | Region | Bottle Price | Order Qty
        (one wine per row, full grid borders, Order Qty left blank for handwriting)
    Contact footer is added by the caller (build_sell_sheet).
    """
    # Logo at top — centred, larger than footer logo
    dist_logo_path = get_distributor_logo_path(tenant["logo_filename"])
    p_logo = doc.add_paragraph()
    p_logo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_logo.add_run().add_picture(dist_logo_path, width=Inches(1.5))

    # Title
    p_title = doc.add_paragraph("Wine Event Order Sheet", style="DocumentTitle")
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER

    _add_rule(doc)

    # Table — 1 header row + 1 row per wine
    sorted_wines = _sort_by_color(wines)
    table = doc.add_table(rows=1 + len(sorted_wines), cols=6)
    _set_table_borders(table)

    # Column widths (total usable ≈ 6.5")
    col_widths = [Inches(1.5), Inches(1.8), Inches(0.6), Inches(1.2), Inches(0.7), Inches(0.7)]
    for row in table.rows:
        for i, cell in enumerate(row.cells):
            cell.width = col_widths[i]

    # Header row
    headers = ["Producer", "Wine", "Vintage", "Region", "Bottle Price", "Order Qty"]
    hdr_row = table.rows[0]
    for i, label in enumerate(headers):
        cell = hdr_row.cells[i]
        p = cell.paragraphs[0]
        run = p.add_run(label)
        run.bold = True
        run.font.name = FONT_HEAD
        run.font.size = Pt(10)
        run.font.color.rgb = COLOR_DARK
        p.paragraph_format.space_before = Pt(2)
        p.paragraph_format.space_after  = Pt(2)

    # Wine rows
    for row_idx, wine in enumerate(sorted_wines, start=1):
        row = table.rows[row_idx]
        producer    = wine.get("producer_name", "")
        wine_name   = wine.get("wine_name", "")
        vintage     = str(wine.get("vintage", "") or "")
        region      = wine.get("appellation", "")
        bottle_price = wine.get("bottle_price")

        try:
            price_str = f"${float(bottle_price):,.2f}" if bottle_price not in (None, "", "0", 0) else "–"
        except (ValueError, TypeError):
            price_str = "–"

        values = [producer, wine_name, vintage, region, price_str, ""]
        for col_idx, val in enumerate(values):
            cell = row.cells[col_idx]
            p = cell.paragraphs[0]
            run = p.add_run(str(val))
            run.font.name = FONT_BODY
            run.font.size = Pt(10)
            run.font.color.rgb = COLOR_DARK
            p.paragraph_format.space_before = Pt(2)
            p.paragraph_format.space_after  = Pt(2)
            # Right-align the price column
            if col_idx == 4:
                p.alignment = WD_ALIGN_PARAGRAPH.RIGHT


def _set_table_borders(table) -> None:
    """Apply full grid borders (all inner and outer lines) to a table."""
    tbl = table._tbl
    tblPr = tbl.tblPr if tbl.tblPr is not None else OxmlElement("w:tblPr")

    tblBorders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        border = OxmlElement(f"w:{side}")
        border.set(qn("w:val"),   "single")
        border.set(qn("w:sz"),    "6")
        border.set(qn("w:space"), "0")
        border.set(qn("w:color"), "1A1A1A")
        tblBorders.append(border)

    # Remove any existing tblBorders before adding new one
    existing = tblPr.find(qn("w:tblBorders"))
    if existing is not None:
        tblPr.remove(existing)
    tblPr.append(tblBorders)


# ── Wine block ────────────────────────────────────────────────────────────────

def _add_wine_block(doc: Document, wine: dict, include_producer: bool = False, spacing=None) -> None:
    """
    Render one wine as:
      Line 1: [Producer  |]  Wine Name  |  Varietal  |  Appellation  |  Vintage   (WineLine)
      Line 2: Tasting note                                                          (TastingNote)
      Line 3: Critic scores (if any)                                               (CriticScores)
      Line 4: Pricing                                                               (PriceInfo)
    """
    wine_name     = wine.get("wine_name", "Wine")
    vintage       = wine.get("vintage", "")
    varietal      = wine.get("varietal", "")
    appellation   = wine.get("appellation", "")
    producer      = wine.get("producer_name", "")
    tasting_note  = wine.get("tasting_note", "")
    critic_scores = wine.get("critic_scores", [])
    bottle_price  = wine.get("bottle_price")
    case_price    = wine.get("case_price")
    case_size     = wine.get("case_size", 12)
    not_found     = wine.get("_not_found", False)

    # Build the single-line wine header
    parts = []
    if include_producer and producer:
        parts.append(str(producer))
    parts.append(str(wine_name))
    if varietal:
        parts.append(str(varietal))
    if appellation:
        parts.append(str(appellation))
    if vintage:
        parts.append(str(vintage))

    p_line = doc.add_paragraph("  |  ".join(parts), style="WineLine")
    p_line.alignment = WD_ALIGN_PARAGRAPH.LEFT
    if spacing:
        p_line.paragraph_format.space_before = spacing

    # Tasting note — 11pt, no italics (fallback notes rendered in ProducerProfile style)
    if tasting_note:
        if tasting_note == FALLBACK_NOTE:
            p_note = doc.add_paragraph(tasting_note, style="ProducerProfile")
        else:
            p_note = doc.add_paragraph(tasting_note, style="TastingNote")
        p_note.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Critic scores
    if critic_scores:
        score_parts = []
        for s in critic_scores:
            abbrev = _abbreviate_critic(s.get("critic", ""))
            val    = s.get("score", "")
            if abbrev and val:
                score_parts.append(f"{abbrev} {val}")
        if score_parts:
            p_scores = doc.add_paragraph("  |  ".join(score_parts), style="CriticScores")
            p_scores.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Pricing
    if not_found:
        p_price = doc.add_paragraph("Price TBD — contact your sales rep", style="PriceInfo")
    else:
        price_parts = []
        try:
            if bottle_price not in (None, "", "0", 0):
                price_parts.append(f"Bottle: ${float(bottle_price):,.2f}")
        except (ValueError, TypeError):
            pass
        try:
            if case_price not in (None, "", "0", 0):
                price_parts.append(f"Case ({case_size}): ${float(case_price):,.2f}")
        except (ValueError, TypeError):
            pass
        p_price = doc.add_paragraph(
            "    ".join(price_parts) if price_parts else "Pricing on request",
            style="PriceInfo",
        )
    p_price.alignment = WD_ALIGN_PARAGRAPH.LEFT


# ── Footer: contact info + logo ───────────────────────────────────────────────

def _add_contact_footer(doc: Document, tenant: dict, rep: dict) -> None:
    """
    At the bottom of the document:
      1. Horizontal rule
      2. Rep contact info — single line, 11pt grey
      3. Distributor logo — 0.9" wide, left-aligned
    """
    _add_rule(doc)

    # Contact line
    contact_parts = []
    if rep.get("name"):
        contact_parts.append(rep["name"])
    if rep.get("title"):
        contact_parts.append(rep["title"])
    if rep.get("phone"):
        contact_parts.append(rep["phone"])
    if rep.get("email"):
        contact_parts.append(rep["email"])
    if rep.get("website"):
        contact_parts.append(rep["website"])

    p_contact = doc.add_paragraph("  ·  ".join(contact_parts), style="ContactInfo")
    p_contact.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Distributor logo — small, left-aligned
    dist_logo_path = get_distributor_logo_path(tenant["logo_filename"])
    p_logo = doc.add_paragraph()
    p_logo.alignment = WD_ALIGN_PARAGRAPH.LEFT
    p_logo.paragraph_format.space_before = Pt(0)
    p_logo.paragraph_format.space_after  = Pt(0)
    p_logo.add_run().add_picture(dist_logo_path, width=LOGO_WIDTH_DIST)


# ── Wine color classification & sorting ───────────────────────────────────────

def _classify_wine_color(wine: dict) -> str:
    """Return 'red' | 'white' | 'rosé' | 'sparkling' | 'unknown'."""
    # Prefer an explicit wine_color column in the sheet
    color = wine.get("wine_color", "").lower().strip()
    if color in ("red", "white", "rosé", "rose", "sparkling"):
        return color

    varietal = wine.get("varietal", "").lower()

    _SPARKLING = {
        "champagne", "prosecco", "cava", "crémant", "cremant", "sparkling",
        "pétillant", "petillant", "franciacorta", "sekt", "brut",
        "blanc de blancs", "blanc de noirs",
    }
    _ROSE = {"rosé", "rose", "rosato", "provence"}
    _RED  = {
        "cabernet", "merlot", "pinot noir", "syrah", "shiraz", "zinfandel",
        "malbec", "tempranillo", "sangiovese", "nebbiolo", "grenache",
        "mourvedre", "petite sirah", "barbera", "dolcetto", "montepulciano",
        "primitivo", "nero d'avola", "aglianico", "corvina", "red blend", "red",
        "garnacha", "touriga", "carignan", "cinsault",
    }
    _WHITE = {
        "chardonnay", "sauvignon blanc", "pinot grigio", "pinot gris",
        "riesling", "gewurztraminer", "viognier", "roussanne", "marsanne",
        "chenin blanc", "gruner veltliner", "albarino", "verdejo", "torrontes",
        "vermentino", "fiano", "greco", "trebbiano", "soave", "white blend",
        "white", "muscat", "pinot blanc",
    }

    for kw in _SPARKLING:
        if kw in varietal:
            return "sparkling"
    for kw in _ROSE:
        if kw in varietal:
            return "rosé"
    for kw in _RED:
        if kw in varietal:
            return "red"
    for kw in _WHITE:
        if kw in varietal:
            return "white"

    return "unknown"


def _sort_by_color(wines: list[dict]) -> list[dict]:
    """Sort wines: Red → White → Rosé → Sparkling → Unknown."""
    return sorted(wines, key=lambda w: _COLOR_ORDER.get(_classify_wine_color(w), 99))


# ── XML / border helpers ──────────────────────────────────────────────────────

def _add_rule(doc: Document) -> None:
    """Full-width thick horizontal rule."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(1)
    p.paragraph_format.space_after  = Pt(1)
    # Collapse the empty paragraph line height so it doesn't eat vertical space
    p.paragraph_format.line_spacing = Pt(2)
    _set_paragraph_border(p, "bottom", "single", "12", "1A1A1A")


def _add_light_rule(doc: Document) -> None:
    """Light dashed separator between wine entries."""
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(1)
    p.paragraph_format.space_after  = Pt(1)
    p.paragraph_format.line_spacing = Pt(2)
    _set_paragraph_border(p, "bottom", "dashed", "6", "AAAAAA")


def _set_paragraph_border(p, side: str, style: str, size: str, color: str) -> None:
    pPr  = p._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    border = OxmlElement(f"w:{side}")
    border.set(qn("w:val"),   style)
    border.set(qn("w:sz"),    size)
    border.set(qn("w:space"), "1")
    border.set(qn("w:color"), color)
    pBdr.append(border)
    pPr.append(pBdr)


def _abbreviate_critic(critic: str) -> str:
    mapping = {
        "Wine Spectator":               "WS",
        "Robert Parker / Wine Advocate": "RP",
        "Jeb Dunnuck":                  "JD",
        "Vinous":                       "Vinous",
        "James Suckling":               "JS",
        "Wine Enthusiast":              "WE",
        "Decanter":                     "Dec",
    }
    return mapping.get(critic, critic)


# ── BTG Proposal layout ─────────────────────────────────────────────────────

def _build_btg_proposal(doc: Document, wines: list[dict], tenant: dict, rep: dict,
                        outlet_profile: dict | None = None) -> None:
    """
    By-the-glass proposal with pour cost analysis.
    Shows: Wine | Bottle Price | Suggested Glass Price | Pour Cost % | Margin/Glass
    Includes tasting notes below each wine entry.
    """
    # Header
    dist_logo_path = get_distributor_logo_path(tenant["logo_filename"])
    p_logo = doc.add_paragraph()
    p_logo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_logo.add_run().add_picture(dist_logo_path, width=Inches(1.2))

    p_title = doc.add_paragraph("By-the-Glass Proposal", style="DocumentTitle")
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER

    if outlet_profile and outlet_profile.get("outlet_name"):
        p_sub = doc.add_paragraph(
            f"Prepared for {outlet_profile['outlet_name']}",
            style="ProducerProfile",
        )
        p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER

    _add_rule(doc)

    # BTG analysis for each wine
    sorted_wines = _sort_by_color(wines)
    for i, wine in enumerate(sorted_wines):
        _add_btg_wine_block(doc, wine)
        if i < len(sorted_wines) - 1:
            _add_light_rule(doc)


def _add_btg_wine_block(doc: Document, wine: dict) -> None:
    """Render one wine as a BTG proposal entry with pour cost math."""
    producer = wine.get("producer_name", "")
    wine_name = wine.get("wine_name", "Wine")
    varietal = wine.get("varietal", "")
    vintage = wine.get("vintage", "")
    appellation = wine.get("appellation", "")
    tasting_note = wine.get("tasting_note", "")
    bottle_price = wine.get("bottle_price")

    # Wine header
    parts = []
    if producer:
        parts.append(str(producer))
    parts.append(str(wine_name))
    if varietal:
        parts.append(str(varietal))
    if appellation:
        parts.append(str(appellation))
    if vintage:
        parts.append(str(vintage))

    p_line = doc.add_paragraph("  |  ".join(parts), style="WineLine")
    p_line.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Tasting note
    if tasting_note:
        p_note = doc.add_paragraph(tasting_note, style="TastingNote")
        p_note.alignment = WD_ALIGN_PARAGRAPH.LEFT

    # Pour cost analysis
    try:
        bp = float(bottle_price) if bottle_price not in (None, "", "0", 0) else 0
    except (ValueError, TypeError):
        bp = 0

    if bp > 0:
        # Standard: 5oz pour, ~5 glasses per 750ml bottle
        pours_per_bottle = 5
        cost_per_pour = bp / pours_per_bottle

        # Suggest glass price at ~30% pour cost (industry standard)
        suggested_glass_price = round(cost_per_pour / 0.30, 0)
        actual_pour_cost = (cost_per_pour / suggested_glass_price * 100) if suggested_glass_price else 0
        margin_per_glass = suggested_glass_price - cost_per_pour

        price_text = (
            f"Bottle: ${bp:,.2f}  |  "
            f"Suggested Glass: ${suggested_glass_price:,.0f}  |  "
            f"Pour Cost: {actual_pour_cost:.0f}%  |  "
            f"Margin/Glass: ${margin_per_glass:,.2f}"
        )
    else:
        price_text = "Pricing on request"

    p_price = doc.add_paragraph(price_text, style="PriceInfo")
    p_price.alignment = WD_ALIGN_PARAGRAPH.LEFT


# ── Themed/Seasonal sheet layout ─────────────────────────────────────────────

_THEMED_TITLES = {
    "seasonal": "Seasonal Selections",
    "competitive": "Competitive Comparison",
    "portfolio_overview": "Complete Portfolio",
}


def _build_themed_sheet(doc: Document, wines: list[dict], tenant: dict, rep: dict,
                        sheet_type: str, outlet_profile: dict | None = None) -> None:
    """Build a themed sheet — seasonal, competitive, or portfolio overview."""
    title = _THEMED_TITLES.get(sheet_type, "Featured Selections")

    # Distributor logo at top
    dist_logo_path = get_distributor_logo_path(tenant["logo_filename"])
    p_logo = doc.add_paragraph()
    p_logo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_logo.add_run().add_picture(dist_logo_path, width=Inches(1.2))

    p_title = doc.add_paragraph(title, style="DocumentTitle")
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER

    if outlet_profile and outlet_profile.get("outlet_name"):
        p_sub = doc.add_paragraph(
            f"Curated for {outlet_profile['outlet_name']}",
            style="ProducerProfile",
        )
        p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER

    _add_rule(doc)

    sorted_wines = _sort_by_color(wines)
    for i, wine in enumerate(sorted_wines):
        _add_wine_block(doc, wine, include_producer=True)
        if i < len(sorted_wines) - 1:
            _add_light_rule(doc)
