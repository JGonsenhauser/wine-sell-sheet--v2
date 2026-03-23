"""
One-time migration script: import your existing Excel wine list into Google Sheets.

Usage:
    python import_excel.py --file "my_wine_list.xlsx" --sheet-id "YOUR_GOOGLE_SHEET_ID"

The script will:
1. Read your Excel file
2. Display a column mapping wizard (match your columns to the required schema)
3. Upload the mapped data to your Google Sheet's "wine_list" tab
4. Preserve any existing rows (appends by default; use --overwrite to replace)

Required env vars (or .env file):
    GOOGLE_SERVICE_ACCOUNT_B64  — base64-encoded service account JSON
    GOOGLE_SHEETS_ID            — can also be passed via --sheet-id
"""

import argparse
import base64
import json
import os
import sys

import gspread
import openpyxl
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

load_dotenv()

SCOPES = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]

# Required columns in the target schema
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


def main():
    parser = argparse.ArgumentParser(description="Import Excel wine list to Google Sheets")
    parser.add_argument("--file", required=True, help="Path to your Excel (.xlsx) file")
    parser.add_argument("--sheet-id", help="Google Sheets ID (overrides env var)")
    parser.add_argument(
        "--tab", default="wine_list", help="Worksheet tab name (default: wine_list)"
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Clear the existing tab before uploading (default: append)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the mapped data without uploading",
    )
    args = parser.parse_args()

    sheet_id = args.sheet_id or os.environ.get("GOOGLE_SHEETS_ID", "")
    if not sheet_id:
        print("ERROR: Google Sheets ID not provided. Use --sheet-id or set GOOGLE_SHEETS_ID.")
        sys.exit(1)

    # ── Read Excel ────────────────────────────────────────────────────────────
    print(f"\nReading Excel file: {args.file}")
    wb = openpyxl.load_workbook(args.file)

    print(f"Sheets found: {wb.sheetnames}")
    if len(wb.sheetnames) > 1:
        sheet_name = input(f"Which sheet to import? [{wb.sheetnames[0]}]: ").strip()
        ws = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]
    else:
        ws = wb.active

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        print("ERROR: Excel sheet is empty.")
        sys.exit(1)

    header_row = [str(c).strip() if c is not None else "" for c in rows[0]]
    data_rows = rows[1:]
    print(f"\nFound {len(data_rows)} data rows.")
    print(f"Excel columns: {header_row}\n")

    # ── Column mapping wizard ─────────────────────────────────────────────────
    print("Map your Excel columns to the required schema.")
    print("Press Enter to skip a column (it will be left blank).\n")

    mapping = {}  # schema_col -> excel_col_index (or None)
    for schema_col in REQUIRED_COLUMNS:
        # Try auto-match
        auto_match = _auto_match(schema_col, header_row)
        prompt = f"  {schema_col:20s} <- [{auto_match or 'skip'}]: "
        user_input = input(prompt).strip()

        if user_input == "" and auto_match:
            col_name = auto_match
        elif user_input == "":
            col_name = None
        else:
            col_name = user_input

        if col_name and col_name in header_row:
            mapping[schema_col] = header_row.index(col_name)
        elif col_name:
            print(f"    WARNING: '{col_name}' not found in Excel columns — skipping")
            mapping[schema_col] = None
        else:
            mapping[schema_col] = None

    # ── Build output rows ─────────────────────────────────────────────────────
    output_rows = [REQUIRED_COLUMNS]  # header
    for row in data_rows:
        mapped = []
        for schema_col in REQUIRED_COLUMNS:
            idx = mapping.get(schema_col)
            if idx is not None and idx < len(row):
                val = row[idx]
                mapped.append(str(val) if val is not None else "")
            else:
                # Sensible defaults for optional columns
                if schema_col == "in_stock":
                    mapped.append("TRUE")
                elif schema_col == "case_size":
                    mapped.append("12")
                elif schema_col == "bottle_size":
                    mapped.append("750ml")
                else:
                    mapped.append("")
        output_rows.append(mapped)

    print(f"\nMapped {len(output_rows) - 1} rows.")

    if args.dry_run:
        print("\n--- DRY RUN PREVIEW (first 5 rows) ---")
        for r in output_rows[:6]:
            print(r)
        print("Dry run complete. No data uploaded.")
        return

    # ── Upload to Google Sheets ───────────────────────────────────────────────
    print(f"\nUploading to Google Sheets (ID: {sheet_id}, tab: {args.tab})...")
    client = _get_sheets_client()
    spreadsheet = client.open_by_key(sheet_id)

    try:
        worksheet = spreadsheet.worksheet(args.tab)
    except gspread.WorksheetNotFound:
        worksheet = spreadsheet.add_worksheet(title=args.tab, rows=1000, cols=20)
        print(f"Created new tab: {args.tab}")

    if args.overwrite:
        worksheet.clear()
        worksheet.update("A1", output_rows)
        print(f"Overwrote {len(output_rows) - 1} rows.")
    else:
        # Append (skip the header if sheet already has data)
        existing = worksheet.get_all_values()
        if not existing:
            worksheet.update("A1", output_rows)
        else:
            # Append data rows only (skip header)
            next_row = len(existing) + 1
            worksheet.update(f"A{next_row}", output_rows[1:])
        print(f"Appended {len(output_rows) - 1} rows.")

    print("\nDone! Your wine list is now in Google Sheets.")
    print(f"Open: https://docs.google.com/spreadsheets/d/{sheet_id}")


def _auto_match(schema_col: str, header_row: list[str]) -> str | None:
    """Try to find an obvious match for a schema column in the Excel headers."""
    schema_lower = schema_col.lower().replace("_", " ")
    for h in header_row:
        if not h:
            continue
        if h.lower().replace("_", " ") == schema_lower:
            return h
    # Partial match
    for h in header_row:
        if not h:
            continue
        parts = schema_lower.split()
        if all(p in h.lower() for p in parts):
            return h
    return None


def _get_sheets_client() -> gspread.Client:
    b64 = os.environ.get("GOOGLE_SERVICE_ACCOUNT_B64", "")
    if not b64:
        print("ERROR: GOOGLE_SERVICE_ACCOUNT_B64 not set in environment.")
        sys.exit(1)
    decoded = base64.b64decode(b64)
    creds_dict = json.loads(decoded)
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    return gspread.authorize(creds)


if __name__ == "__main__":
    main()
