"""
Restore wine_list from the ACE pricebook PDF using text extraction.
Parses each wine line, splits brand/product, and uploads to Google Sheets.

Usage:
    python restore_from_pdf.py --dry-run
    python restore_from_pdf.py
"""

import argparse
import base64
import json
import os
import re
import sys

import gspread
import pdfplumber
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

load_dotenv()

SCOPES = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
PDF_PATH = "../ACE Wine and Spirits - Pricebook February 2026 v1.pdf"

REQUIRED_COLUMNS = [
    "producer_name", "wine_name", "vintage", "appellation", "varietal",
    "wine_color", "bottle_price", "case_price", "case_size", "bottle_size",
    "in_stock", "producer_domain", "notes_override",
]

KNOWN_VARIETALS = [
    "Cabernet Sauvignon", "Pinot Noir", "Sauvignon Blanc", "Pinot Gris",
    "Pinot Grigio", "Cabernet Franc", "Petit Verdot", "Red Blend",
    "White Blend", "Bordeaux Blend", "Chenin Blanc", "Gewurztraminer",
    "Chardonnay", "Merlot", "Zinfandel", "Riesling", "Malbec",
    "Tempranillo", "Grenache", "Mourvèdre", "Viognier", "Syrah",
    "Shiraz", "Sangiovese", "Nebbiolo", "Barbera", "Dolcetto",
    "Moscato", "Prosecco", "Champagne", "Sparkling", "Rosé", "Rose",
    "GSM", "Vermentino", "Gruner Veltliner", "Marsanne", "Roussanne",
    "Tinta de Toro", "Brut", "Blanc de Blancs", "Blanc de Noirs",
]
GEO_NOISE = [
    "California", "Oregon", "Washington", "New York", "Texas",
    "France", "Italy", "Spain", "Argentina", "Chile", "Australia",
    "New Zealand", "Portugal", "Germany", "Austria", "South Africa",
]
RED_VARIETALS = {
    "Cabernet Sauvignon", "Pinot Noir", "Merlot", "Syrah", "Shiraz",
    "Zinfandel", "Malbec", "Tempranillo", "Grenache", "Barbera",
    "Dolcetto", "Nebbiolo", "Sangiovese", "Cabernet Franc", "Petit Verdot",
    "Mourvèdre", "GSM", "Red Blend", "Bordeaux Blend", "Tinta de Toro",
}
WHITE_VARIETALS = {
    "Chardonnay", "Sauvignon Blanc", "Pinot Gris", "Pinot Grigio",
    "Riesling", "Gewurztraminer", "Viognier", "Marsanne", "Roussanne",
    "Chenin Blanc", "Vermentino", "Gruner Veltliner", "Moscato",
    "White Blend", "Blanc de Blancs",
}
ROSE_VARIETALS = {"Rosé", "Rose"}
SPARKLING_VARIETALS = {"Champagne", "Sparkling", "Prosecco", "Cava", "Cremant",
                       "Brut", "Blanc de Noirs", "Blanc de Blancs"}

# Regex: wine line ends with:  [pack] [size] [opt: N/A] $ [price] [opt: $ price]
WINE_RE = re.compile(
    r'^(.+?)\s+'                           # brand + product (non-greedy)
    r'(\d{1,2})\s+'                        # pack
    r'(\d{3,4})\s+'                        # size (ml)
    r'(?:N/A\s+)?'                         # optional N/A for bottle price
    r'\$\s*([\d\s,]+\.\d{2})'             # bottle price (may have spaces)
    r'(?:\s+\$\s*([\d\s,]+\.\d{2}))?'     # optional case price
    r'\s*$'
)

# Pure region/section headers (not brand names) — skip these for brand tracking
REGION_HEADERS = {
    "FRANCE", "BURGUNDY", "BEAUJOLAIS", "CHAMPAGNE", "LOIRE", "ALSACE",
    "RHONE", "LANGUEDOC-ROUSSILLON", "GASCONY", "BORDEAUX", "PROVENCE",
    "AIX-EN-PROVENCE", "BANDOL", "ITALY", "PIEDMONT", "TUSCANY", "VENETO",
    "CAMPANIA", "SICILY", "SARDINIA", "SPAIN", "RIOJA", "RIBERA DEL DUERO",
    "ARGENTINA", "CHILE", "AUSTRALIA", "NEW ZEALAND", "USA", "NAPA",
    "SONOMA", "OREGON", "WASHINGTON", "SOUTH AFRICA", "GERMANY",
    "AUSTRIA", "PORTUGAL", "WINE", "BEER", "SPIRITS", "ROSE",
}

# Words that signal end of brand name in a header/intro line
BRAND_STOP_WORDS = {
    "wines", "winery", "estate", "estates", "cellars", "vineyards",
    "vineyard", "partners", "family", "express", "proprietors",
}


def main():
    parser = argparse.ArgumentParser(description="Restore wine_list from PDF pricebook")
    parser.add_argument("--pdf",     default=PDF_PATH)
    parser.add_argument("--tab",     default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    sheet_id = os.environ.get("GOOGLE_SHEETS_ID", "")
    if not sheet_id:
        print("ERROR: GOOGLE_SHEETS_ID not set.")
        sys.exit(1)
    tab_name = args.tab or os.environ.get("WINE_LIST_TAB", "wine_list")

    pdf_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), args.pdf)
    if not os.path.exists(pdf_path):
        print(f"ERROR: PDF not found at {pdf_path}")
        sys.exit(1)

    # ── Extract text lines from all pages ─────────────────────────────────────
    print(f"Reading PDF: {pdf_path}")
    lines = []
    with pdfplumber.open(pdf_path) as pdf:
        print(f"Pages: {len(pdf.pages)}")
        for page in pdf.pages:
            text = page.extract_text()
            if text:
                lines.extend(text.splitlines())

    print(f"Text lines: {len(lines)}")

    # ── Parse wine lines ───────────────────────────────────────────────────────
    wines     = []
    current_brand = ""

    for line in lines:
        line = line.strip()
        if not line:
            continue

        m = WINE_RE.match(line)
        if m:
            brand_product, pack, size, bcost_raw, ccost_raw = m.groups()
            bottle_price = _clean_price(bcost_raw or "")
            case_price   = _clean_price(ccost_raw or "")

            # Split brand from product
            brand, product = _split_brand_product(brand_product, current_brand)
            if brand:
                current_brand = brand

            wine_name, varietal, appellation, vintage = _parse_product(product)
            bottle_size = f"{size}ml"
            wine_color  = _detect_color(varietal, line)

            wines.append({
                "producer_name": brand,
                "wine_name":     wine_name,
                "vintage":       vintage,
                "appellation":   appellation,
                "varietal":      varietal,
                "wine_color":    wine_color,
                "bottle_price":  bottle_price,
                "case_price":    case_price,
                "case_size":     pack,
                "bottle_size":   bottle_size,
                "in_stock":      "TRUE",
                "producer_domain": "",
                "notes_override":  "",
            })
        else:
            # Not a wine line — may be a brand/section header
            upper = line.upper().strip()
            # Skip pure region headers and short lines
            if upper not in REGION_HEADERS and len(line) > 3 and not line[0].isdigit():
                # Could be a producer name intro — extract first meaningful words
                candidate = _extract_brand_from_header(line)
                if candidate:
                    current_brand = candidate

    print(f"Parsed {len(wines)} wines.")
    if not wines:
        print("ERROR: No wines parsed.")
        sys.exit(1)

    # Build output
    output_rows = [REQUIRED_COLUMNS]
    for w in wines:
        output_rows.append([w[c] for c in REQUIRED_COLUMNS])

    # ── Preview ───────────────────────────────────────────────────────────────
    print("\n--- PREVIEW (first 8 rows) ---")
    for r in output_rows[:9]:
        print(f"  {r[0]:<20} | {r[1]:<35} | {r[2]:<6} | {r[5]:<10} | {r[6]:<8} | {r[7]}")
    print()

    if args.dry_run:
        # Also save CSV for inspection
        import csv
        csv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wine_list_preview.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(output_rows)
        print(f"Exported to: {csv_path}")
        print("Dry run complete. No data written to sheet.")
        return

    # ── Upload ────────────────────────────────────────────────────────────────
    confirm = input(f"Upload {len(wines)} wines to '{tab_name}'? [y/N]: ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        sys.exit(0)

    print(f"Connecting to Google Sheets...")
    client      = _get_sheets_client()
    spreadsheet = client.open_by_key(sheet_id)
    try:
        worksheet = spreadsheet.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=tab_name, rows=1000, cols=20)

    worksheet.clear()
    worksheet.update("A1", output_rows)
    print(f"Done. Wrote {len(wines)} rows to '{tab_name}'.")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _split_brand_product(brand_product: str, current_brand: str) -> tuple[str, str]:
    """
    Split a combined 'Brand Product' string into (brand, product).
    Strategy (in order):
    1. If current_brand matches the start of the line, use it.
    2. Find first known varietal → everything before it is the brand.
    3. Default to first 2 words as brand.
    """
    bp    = brand_product.strip()
    words = bp.split()

    # 1. Current brand context
    if current_brand and bp.lower().startswith(current_brand.lower()):
        product = bp[len(current_brand):].strip().lstrip(",- ").strip()
        return current_brand, product

    # 2. Find first known varietal (try 3-word, 2-word, 1-word spans)
    for i in range(min(6, len(words))):
        for length in [3, 2, 1]:
            if i + length <= len(words):
                candidate = " ".join(words[i:i + length])
                if any(candidate.lower() == v.lower() for v in KNOWN_VARIETALS):
                    brand   = " ".join(words[:i]) if i > 0 else current_brand
                    product = " ".join(words[i:])
                    return (brand or current_brand), product

    # 3. Default: first 2 words as brand
    if len(words) > 2:
        brand   = " ".join(words[:2])
        product = " ".join(words[2:])
        return brand, product

    return current_brand, bp


def _extract_brand_from_header(line: str) -> str:
    """Extract a producer brand name from a non-wine header/intro line.
    Stops at known brand-description words like 'Wines', 'Winery', etc."""
    words = line.strip().split()
    brand_words = []
    for w in words[:5]:
        cleaned = re.sub(r'[^A-Za-zÀ-ÿ0-9&+\-]', '', w)
        if not cleaned:
            break
        if cleaned.lower() in BRAND_STOP_WORDS:
            break  # e.g. stop before "Wines" in "CAGE Wines - ..."
        if cleaned[0].isupper() or cleaned in ("&", "+"):
            brand_words.append(cleaned)
        else:
            break
    return " ".join(brand_words) if brand_words else ""


def _parse_product(product: str):
    """Split product string into (wine_name, varietal, appellation, vintage)."""
    # Strip parenthetical colour hints like (Red), (Blanc)
    product = re.sub(r'\(Red\)|\(Blanc\)|\(Rose\)', '', product, flags=re.IGNORECASE).strip()
    # Strip trailing **
    product = product.rstrip('*').strip()

    vintage_match = re.search(r'\b(19|20)\d{2}\b', product)
    vintage   = vintage_match.group(0) if vintage_match else ""
    remainder = product.replace(vintage, "").strip() if vintage else product

    varietal = ""
    for v in sorted(KNOWN_VARIETALS, key=len, reverse=True):
        if re.search(re.escape(v), remainder, re.IGNORECASE):
            varietal  = v
            remainder = re.sub(re.escape(v), "", remainder, flags=re.IGNORECASE).strip()
            break

    for geo in GEO_NOISE:
        remainder = re.sub(r'\b' + re.escape(geo) + r'\b', "", remainder, flags=re.IGNORECASE).strip()

    appellation = re.sub(r'[,\s]{2,}', ' ', remainder).strip().strip(',').strip()
    parts     = [p for p in [varietal, appellation] if p]
    wine_name = " ".join(parts) if parts else product.strip()
    return wine_name, varietal, appellation, vintage


def _detect_color(varietal: str, line: str = "") -> str:
    v  = varietal.strip()
    vl = v.lower()
    ll = line.lower()
    for rv in RED_VARIETALS:
        if rv.lower() == vl: return "Red"
    for wv in WHITE_VARIETALS:
        if wv.lower() == vl: return "White"
    for rsv in ROSE_VARIETALS:
        if rsv.lower() == vl: return "Rose"
    for sv in SPARKLING_VARIETALS:
        if sv.lower() == vl: return "Sparkling"
    if "blanc" in vl or "grigio" in vl or "gris" in vl or "white" in vl: return "White"
    if "noir" in vl or "red" in vl or "rosso" in vl or "tinto" in vl:    return "Red"
    if "ros" in vl or "(rosé)" in ll or "(rose)" in ll:                   return "Rose"
    if "brut" in vl or "champagne" in ll or "sparkling" in ll:            return "Sparkling"
    if "(red)" in ll:   return "Red"
    if "(white)" in ll or "(blanc)" in ll: return "White"
    return ""


def _clean_price(val: str) -> str:
    if not val: return ""
    # Remove spaces between digits (PDF artifact: "7 5.00" → "75.00", "2 84.00" → "284.00")
    val = re.sub(r'(\d)\s+(\d)', r'\1\2', val)
    val = val.replace(',', '').replace('$', '').strip()
    try:
        return str(float(val))
    except ValueError:
        return ""


def _get_sheets_client() -> gspread.Client:
    b64 = os.environ.get("GOOGLE_SERVICE_ACCOUNT_B64", "")
    if not b64:
        print("ERROR: GOOGLE_SERVICE_ACCOUNT_B64 not set.")
        sys.exit(1)
    creds = Credentials.from_service_account_info(
        json.loads(base64.b64decode(b64)), scopes=SCOPES
    )
    return gspread.authorize(creds)


if __name__ == "__main__":
    main()
