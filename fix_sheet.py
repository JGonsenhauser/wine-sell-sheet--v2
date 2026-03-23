"""
One-time repair script: column A of the wine_list tab contains comma-separated
values. This script splits each row, parses the Product field into wine_name /
varietal / appellation / vintage, cleans prices, and rewrites the sheet.

Usage:
    python fix_sheet.py              # full run (overwrites sheet)
    python fix_sheet.py --dry-run    # preview only, no writes

Required env vars (or .env file):
    GOOGLE_SERVICE_ACCOUNT_B64  -- base64-encoded service account JSON
    GOOGLE_SHEETS_ID            -- target spreadsheet
"""

import argparse
import base64
import csv
import io
import json
import os
import re
import sys

import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

load_dotenv()

SCOPES = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]

REQUIRED_COLUMNS = [
    "producer_name",
    "wine_name",
    "vintage",
    "appellation",
    "varietal",
    "wine_color",
    "bottle_price",
    "case_price",
    "case_size",
    "bottle_size",
    "in_stock",
    "producer_domain",
    "notes_override",
]

DEFAULTS = {
    "in_stock": "TRUE",
    "case_size": "12",
    "bottle_size": "750ml",
    "wine_color": "",
}

RED_VARIETALS = {
    "Cabernet Sauvignon", "Pinot Noir", "Merlot", "Syrah", "Shiraz",
    "Zinfandel", "Malbec", "Tempranillo", "Grenache", "Barbera",
    "Dolcetto", "Nebbiolo", "Sangiovese", "Cabernet Franc", "Petit Verdot",
    "Mourvèdre", "GSM", "Red Blend", "Bordeaux Blend",
}
WHITE_VARIETALS = {
    "Chardonnay", "Sauvignon Blanc", "Pinot Gris", "Pinot Grigio",
    "Riesling", "Gewurztraminer", "Viognier", "Marsanne", "Roussanne",
    "Chenin Blanc", "Vermentino", "Gruner Veltliner", "Moscato", "White Blend",
}
ROSE_VARIETALS = {"Rosé", "Rose"}
SPARKLING_VARIETALS = {"Champagne", "Sparkling", "Prosecco", "Cava", "Cremant"}

# Known varietals — longest match wins
KNOWN_VARIETALS = [
    "Cabernet Sauvignon", "Pinot Noir", "Sauvignon Blanc", "Pinot Gris",
    "Pinot Grigio", "Cabernet Franc", "Petit Verdot", "Red Blend",
    "White Blend", "Bordeaux Blend", "Chenin Blanc", "Gewurztraminer",
    "Chardonnay", "Merlot", "Zinfandel", "Riesling", "Malbec",
    "Tempranillo", "Grenache", "Mourvèdre", "Viognier", "Syrah",
    "Shiraz", "Sangiovese", "Nebbiolo", "Barbera", "Dolcetto",
    "Moscato", "Prosecco", "Champagne", "Sparkling", "Rosé", "Rose",
    "GSM", "Vermentino", "Gruner Veltliner", "Marsanne", "Roussanne",
]

# State/country words to strip when extracting appellation
GEO_NOISE = [
    "California", "Oregon", "Washington", "New York", "Texas",
    "France", "Italy", "Spain", "Argentina", "Chile", "Australia",
    "New Zealand", "Portugal", "Germany", "Austria", "South Africa",
]


def main():
    parser = argparse.ArgumentParser(description="Fix wine_list tab: split column A CSV rows")
    parser.add_argument("--tab", default=None, help="Worksheet tab name (default: $WINE_LIST_TAB or wine_list)")
    parser.add_argument("--dry-run", action="store_true", help="Preview only, no writes")
    parser.add_argument("--export", default="wine_list_preview.csv", metavar="FILE", help="Export parsed rows to CSV for inspection (default: wine_list_preview.csv)")
    args = parser.parse_args()

    sheet_id = os.environ.get("GOOGLE_SHEETS_ID", "")
    if not sheet_id:
        print("ERROR: GOOGLE_SHEETS_ID not set.")
        sys.exit(1)

    tab_name = args.tab or os.environ.get("WINE_LIST_TAB", "wine_list")

    # ── Connect ───────────────────────────────────────────────────────────────
    print(f"\nConnecting to Google Sheets (ID: {sheet_id}, tab: {tab_name})...")
    client = _get_sheets_client()
    spreadsheet = client.open_by_key(sheet_id)

    try:
        worksheet = spreadsheet.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        available = [ws.title for ws in spreadsheet.worksheets()]
        print(f"ERROR: Tab '{tab_name}' not found.")
        print(f"Available tabs: {available}")
        sys.exit(1)

    # ── Read column A ─────────────────────────────────────────────────────────
    col_a = worksheet.col_values(1)
    if not col_a:
        print("ERROR: Column A is empty.")
        sys.exit(1)

    print(f"Found {len(col_a)} rows in column A.")

    # ── Parse CSV rows (fix $X,XXX price commas before splitting) ─────────────
    parsed_rows = []
    for raw in col_a:
        if not raw or not raw.strip():
            continue
        # Collapse dollar-amount commas so $1,020.00 doesn't split
        fixed = re.sub(r'\$(\d{1,3}),(\d{3})', r'$\1\2', raw)
        reader = csv.reader(io.StringIO(fixed))
        row = next(reader, [])
        row = [cell.strip() for cell in row]
        if any(cell for cell in row):
            parsed_rows.append(row)

    if not parsed_rows:
        print("ERROR: No parseable rows found.")
        sys.exit(1)

    # ── Identify header and data rows ─────────────────────────────────────────
    header_row = [h.strip() for h in parsed_rows[0]]
    data_rows = parsed_rows[1:]
    print(f"Header: {header_row}")
    print(f"Data rows: {len(data_rows)}\n")

    # Map source column names to indices
    def col(name):
        for variant in [name, name.lower(), name.upper(), name.title()]:
            if variant in header_row:
                return header_row.index(variant)
        return None

    idx_brand   = col("Brand")
    idx_product = col("Product")
    idx_pack    = col("Pack")
    idx_size    = col("Size")
    idx_bcost   = col("Bottle_Cost")
    idx_ccost   = col("Case_Cost")
    idx_notes   = col("Notes")

    print("Column mapping:")
    print(f"  Brand        -> producer_name  (col {idx_brand})")
    print(f"  Product      -> parsed into wine_name/varietal/appellation/vintage (col {idx_product})")
    print(f"  Pack         -> case_size       (col {idx_pack})")
    print(f"  Size         -> bottle_size     (col {idx_size})")
    print(f"  Bottle_Cost  -> bottle_price    (col {idx_bcost})")
    print(f"  Case_Cost    -> case_price      (col {idx_ccost})")
    print(f"  Notes        -> notes_override  (col {idx_notes})")
    print()

    # ── Build output rows ─────────────────────────────────────────────────────
    output_rows = [REQUIRED_COLUMNS]
    skipped = 0

    for row in data_rows:
        def get(idx):
            return row[idx].strip() if idx is not None and idx < len(row) else ""

        producer   = get(idx_brand)
        product    = get(idx_product)
        pack       = get(idx_pack)
        size_val   = get(idx_size)
        bcost      = _clean_price(get(idx_bcost))
        ccost      = _clean_price(get(idx_ccost))
        notes      = get(idx_notes)

        # Skip blank or section-header rows (no product or price)
        if not product or (not bcost and not ccost):
            skipped += 1
            continue

        wine_name, varietal, appellation, vintage = _parse_product(product)

        # Normalise bottle size
        bottle_size = f"{size_val}ml" if size_val and not size_val.lower().endswith("ml") else (size_val or "750ml")
        case_size   = pack or "12"
        wine_color  = _detect_color(varietal)

        output_rows.append([
            producer,       # producer_name
            wine_name,      # wine_name
            vintage,        # vintage
            appellation,    # appellation
            varietal,       # varietal
            wine_color,     # wine_color
            bcost,          # bottle_price
            ccost,          # case_price
            case_size,      # case_size
            bottle_size,    # bottle_size
            "TRUE",         # in_stock
            "",             # producer_domain
            notes,          # notes_override
        ])

    print(f"Built {len(output_rows) - 1} rows ({skipped} skipped).\n")

    # ── Export to CSV ─────────────────────────────────────────────────────────
    export_path = args.export
    with open(export_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerows(output_rows)
    print(f"Exported to: {os.path.abspath(export_path)}")
    print("Open that file in Excel to inspect all rows before committing.\n")

    # ── Preview ───────────────────────────────────────────────────────────────
    print("--- PREVIEW (first 5 data rows) ---")
    preview = output_rows[:6]
    widths = [max(len(str(r[i])) for r in preview) for i in range(len(REQUIRED_COLUMNS))]
    for r in preview:
        print("  " + "  |  ".join(str(v).ljust(widths[i]) for i, v in enumerate(r)))
    print()

    if args.dry_run:
        print("Dry run complete. No data written to sheet.")
        return

    # ── Confirm and write ─────────────────────────────────────────────────────
    confirm = input(f"Overwrite '{tab_name}' with {len(output_rows) - 1} rows? [y/N]: ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        sys.exit(0)

    worksheet.clear()
    worksheet.update("A1", output_rows)
    print(f"\nDone! Wrote {len(output_rows) - 1} rows to '{tab_name}'.")
    print(f"Open: https://docs.google.com/spreadsheets/d/{sheet_id}")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _parse_product(product: str):
    """Split a product string like 'Pinot Noir Russian River Valley California 2021'
    into (wine_name, varietal, appellation, vintage)."""

    # Extract vintage (4-digit year)
    vintage_match = re.search(r'\b(19|20)\d{2}\b', product)
    vintage = vintage_match.group(0) if vintage_match else ""
    remainder = product.replace(vintage, "").strip() if vintage else product

    # Extract varietal (longest known match)
    varietal = ""
    for v in sorted(KNOWN_VARIETALS, key=len, reverse=True):
        pattern = re.compile(re.escape(v), re.IGNORECASE)
        if pattern.search(remainder):
            varietal = v
            remainder = pattern.sub("", remainder).strip()
            break

    # Strip trailing geographic noise (state/country names)
    for geo in GEO_NOISE:
        remainder = re.sub(r'\b' + re.escape(geo) + r'\b', "", remainder, flags=re.IGNORECASE).strip()

    # Clean up leftover whitespace
    appellation = re.sub(r'\s{2,}', ' ', remainder).strip()

    # Build wine_name: varietal + appellation
    parts = [p for p in [varietal, appellation] if p]
    wine_name = " ".join(parts) if parts else product

    return wine_name, varietal, appellation, vintage


def _detect_color(varietal: str) -> str:
    """Infer Red / White / Rosé / Sparkling from varietal name."""
    v = varietal.strip()
    for rv in RED_VARIETALS:
        if rv.lower() == v.lower():
            return "Red"
    for wv in WHITE_VARIETALS:
        if wv.lower() == v.lower():
            return "White"
    for rsv in ROSE_VARIETALS:
        if rsv.lower() == v.lower():
            return "Rose"
    for sv in SPARKLING_VARIETALS:
        if sv.lower() == v.lower():
            return "Sparkling"
    # Fallback: check if varietal name contains color hints
    vl = v.lower()
    if "blanc" in vl or "grigio" in vl or "gris" in vl or "white" in vl:
        return "White"
    if "noir" in vl or "red" in vl or "rosso" in vl or "tinto" in vl:
        return "Red"
    if "ros" in vl:
        return "Rose"
    return ""


def _clean_price(val: str) -> str:
    """Strip $ and commas, return plain decimal string or empty."""
    if not val:
        return ""
    cleaned = val.replace("$", "").replace(",", "").strip()
    try:
        return str(float(cleaned))
    except ValueError:
        return ""


def _get_sheets_client() -> gspread.Client:
    b64 = os.environ.get("GOOGLE_SERVICE_ACCOUNT_B64", "")
    if not b64:
        print("ERROR: GOOGLE_SERVICE_ACCOUNT_B64 not set.")
        sys.exit(1)
    decoded = base64.b64decode(b64)
    creds_dict = json.loads(decoded)
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    return gspread.authorize(creds)


if __name__ == "__main__":
    main()
