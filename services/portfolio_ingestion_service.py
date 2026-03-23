"""
Portfolio Ingestion Service — handles email-based portfolio updates for tenants.

Admin users trigger portfolio updates by sending an email with a specific
subject line format:

    Subject: UPDATE PORTFOLIO: <tenant_id>

The email must have an attachment (PDF or Excel) containing the updated wine
list.  The service:
  1. Validates the sender is an admin for the specified tenant
  2. Extracts wines from the attachment using LLM-powered parsing
  3. Diffs the extracted wines against the current Google Sheet
  4. Sends a confirmation email with the diff summary
  5. On reply confirmation ("YES"), applies the changes to the sheet

Security:
  - Only registered reps (from tenants.json) can trigger updates
  - The tenant_id in the subject must match the sender's tenant
  - Changes require explicit email confirmation before applying
"""

import base64
import email
import io
import json
import logging
import os
import re
import tempfile
import threading

from openai import OpenAI
from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

# Subject line pattern for portfolio updates
UPDATE_SUBJECT_RE = re.compile(
    r"UPDATE\s+PORTFOLIO\s*:\s*(.+)",
    re.IGNORECASE,
)

# Confirmation pattern for applying changes
CONFIRM_RE = re.compile(r"\bYES\b", re.IGNORECASE)


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
    return _client


def is_portfolio_update(subject: str) -> bool:
    """Check if an email subject line indicates a portfolio update request."""
    return bool(UPDATE_SUBJECT_RE.search(subject or ""))


def extract_tenant_id(subject: str) -> str | None:
    """Extract the tenant_id from a portfolio update subject line."""
    match = UPDATE_SUBJECT_RE.search(subject or "")
    if match:
        return match.group(1).strip().lower().replace(" ", "_")
    return None


# ── Attachment extraction ────────────────────────────────────────────────────

def extract_attachment(msg: email.message.Message) -> tuple[bytes | None, str]:
    """
    Extract the first PDF or Excel attachment from an email.
    Returns (file_bytes, filename) or (None, "") if no suitable attachment found.
    """
    for part in msg.walk():
        disposition = str(part.get("Content-Disposition", ""))
        if "attachment" not in disposition:
            continue

        filename = part.get_filename() or ""
        content_type = part.get_content_type() or ""

        is_pdf = (
            filename.lower().endswith(".pdf")
            or "pdf" in content_type.lower()
        )
        is_excel = (
            filename.lower().endswith((".xlsx", ".xls", ".csv"))
            or "spreadsheet" in content_type.lower()
            or "excel" in content_type.lower()
        )

        if is_pdf or is_excel:
            payload = part.get_payload(decode=True)
            if payload:
                logger.info("Extracted attachment: %s (%d bytes)", filename, len(payload))
                return payload, filename

    return None, ""


# ── LLM-powered wine extraction from pricebook ──────────────────────────────

PRICEBOOK_PARSER_PROMPT = """\
You are parsing a wine distributor pricebook document.  Extract every wine
entry you can find with these fields:

- producer_name: winery or producer name
- wine_name: specific wine label, tier, or name
- vintage: year (or "NV" for non-vintage)
- varietal: grape variety
- appellation: region or appellation
- bottle_price: price per bottle in USD (number only, no $)
- case_price: price per case in USD (number only, no $)
- case_size: bottles per case (default 12 if not specified)
- bottle_size: e.g. "750ml" (default "750ml" if not specified)

The document format varies by distributor.  Adapt to whatever layout you see.
Extract ALL wines, not just a sample.

Return ONLY valid JSON:
{
  "wines": [
    {
      "producer_name": "Caymus",
      "wine_name": "Special Selection Cabernet Sauvignon",
      "vintage": "2021",
      "varietal": "Cabernet Sauvignon",
      "appellation": "Napa Valley",
      "bottle_price": 89.99,
      "case_price": 539.94,
      "case_size": 6,
      "bottle_size": "750ml"
    }
  ]
}

If a field is not available, set it to null.
If no wines can be extracted, return {"wines": []}."""


def parse_pricebook(file_bytes: bytes, filename: str) -> list[dict]:
    """
    Parse a pricebook attachment (PDF or Excel) using LLM.

    For PDFs: extracts text first, then sends to LLM for structured parsing.
    For Excel/CSV: reads directly and sends content to LLM.

    Returns a list of wine dicts.
    """
    # Extract text content based on file type
    text_content = ""

    if filename.lower().endswith(".pdf"):
        text_content = _extract_pdf_text(file_bytes)
    elif filename.lower().endswith(".csv"):
        text_content = file_bytes.decode("utf-8", errors="replace")
    elif filename.lower().endswith((".xlsx", ".xls")):
        text_content = _extract_excel_text(file_bytes, filename)
    else:
        text_content = file_bytes.decode("utf-8", errors="replace")

    if not text_content or len(text_content.strip()) < 20:
        logger.warning("Pricebook extraction yielded insufficient text from %s", filename)
        return []

    # Truncate very long documents to avoid token limits
    max_chars = 50000
    if len(text_content) > max_chars:
        logger.info("Truncating pricebook text from %d to %d chars", len(text_content), max_chars)
        text_content = text_content[:max_chars]

    # Send to LLM for structured parsing
    client = _get_client()
    try:
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": PRICEBOOK_PARSER_PROMPT},
                {"role": "user", "content": text_content},
            ],
            temperature=0.0,
        )
        data = json.loads(response.choices[0].message.content)
        wines = data.get("wines", [])
        logger.info("Extracted %d wines from pricebook %s", len(wines), filename)
        return wines
    except Exception as exc:
        logger.error("LLM pricebook parsing failed for %s: %s", filename, exc)
        return []


def _extract_pdf_text(file_bytes: bytes) -> str:
    """Extract text from a PDF using pdfplumber (if available) or basic fallback."""
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            pages = []
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    pages.append(text)
            return "\n\n".join(pages)
    except ImportError:
        logger.warning("pdfplumber not installed — attempting basic PDF text extraction")
        # Fallback: try PyPDF2
        try:
            from PyPDF2 import PdfReader
            reader = PdfReader(io.BytesIO(file_bytes))
            pages = []
            for page in reader.pages:
                text = page.extract_text()
                if text:
                    pages.append(text)
            return "\n\n".join(pages)
        except ImportError:
            logger.error("No PDF reader available (install pdfplumber or PyPDF2)")
            return ""


def _extract_excel_text(file_bytes: bytes, filename: str) -> str:
    """Extract content from an Excel file as a text table."""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        sheets_text = []
        for ws in wb.worksheets:
            rows = []
            for row in ws.iter_rows(values_only=True):
                cells = [str(c) if c is not None else "" for c in row]
                rows.append("\t".join(cells))
            sheets_text.append(f"--- Sheet: {ws.title} ---\n" + "\n".join(rows))
        return "\n\n".join(sheets_text)
    except Exception as exc:
        logger.error("Excel extraction failed for %s: %s", filename, exc)
        return ""


# ── Diff against current sheet ───────────────────────────────────────────────

def compute_diff(
    new_wines: list[dict],
    current_wines: list[dict],
) -> dict:
    """
    Compare new wines from pricebook against current wines in the Google Sheet.

    Returns:
        {
            "added": [list of wine dicts that are new],
            "removed": [list of wine dicts no longer in pricebook],
            "price_changed": [{"wine": dict, "old_price": x, "new_price": y}],
            "unchanged": int,
        }
    """

    def _wine_key(w: dict) -> str:
        """Create a normalised key for matching wines."""
        producer = str(w.get("producer_name", "")).lower().strip()
        name = str(w.get("wine_name", "")).lower().strip()
        vintage = str(w.get("vintage", "")).strip()
        return f"{producer}|{name}|{vintage}"

    current_map = {_wine_key(w): w for w in current_wines}
    new_map = {_wine_key(w): w for w in new_wines}

    added = []
    price_changed = []
    unchanged_count = 0

    for key, new_w in new_map.items():
        if key not in current_map:
            added.append(new_w)
        else:
            cur_w = current_map[key]
            try:
                old_price = float(cur_w.get("bottle_price") or 0)
                new_price = float(new_w.get("bottle_price") or 0)
                if old_price != new_price and new_price > 0:
                    price_changed.append({
                        "wine": new_w,
                        "old_bottle_price": old_price,
                        "new_bottle_price": new_price,
                    })
                else:
                    unchanged_count += 1
            except (ValueError, TypeError):
                unchanged_count += 1

    removed = [w for key, w in current_map.items() if key not in new_map]

    return {
        "added": added,
        "removed": removed,
        "price_changed": price_changed,
        "unchanged": unchanged_count,
    }


def format_diff_summary(diff: dict) -> str:
    """Format a diff into a human-readable email summary."""
    lines = ["Portfolio Update Summary\n"]

    if diff["added"]:
        lines.append(f"\n NEW WINES ({len(diff['added'])}):")
        for w in diff["added"][:20]:  # cap at 20 for readability
            lines.append(f"  + {w.get('producer_name', '?')} — {w.get('wine_name', '?')} "
                        f"({w.get('vintage', 'NV')}) ${w.get('bottle_price', '?')}")
        if len(diff["added"]) > 20:
            lines.append(f"  ... and {len(diff['added']) - 20} more")

    if diff["price_changed"]:
        lines.append(f"\n PRICE CHANGES ({len(diff['price_changed'])}):")
        for pc in diff["price_changed"][:20]:
            w = pc["wine"]
            lines.append(
                f"  ~ {w.get('producer_name', '?')} — {w.get('wine_name', '?')} "
                f"({w.get('vintage', 'NV')}): "
                f"${pc['old_bottle_price']:.2f} → ${pc['new_bottle_price']:.2f}"
            )

    if diff["removed"]:
        lines.append(f"\n REMOVED ({len(diff['removed'])}):")
        for w in diff["removed"][:20]:
            lines.append(f"  - {w.get('producer_name', '?')} — {w.get('wine_name', '?')} "
                        f"({w.get('vintage', 'NV')})")
        if len(diff["removed"]) > 20:
            lines.append(f"  ... and {len(diff['removed']) - 20} more")

    lines.append(f"\n Unchanged: {diff['unchanged']} wine(s)")
    lines.append(
        "\n\nReply YES to apply these changes to the Google Sheet."
        "\nReply NO or ignore to cancel."
    )

    return "\n".join(lines)
