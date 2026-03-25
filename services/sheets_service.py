"""
Google Sheets service — authenticates via service account and fuzzy-matches
wines from the user's master wine list.

Also manages the 'producers' tab for caching verified producer info, and
tasting note caching on the wine_list tab.
"""

import base64
import json
import logging
import os
import tempfile
from datetime import date

import gspread
from google.oauth2.service_account import Credentials
from rapidfuzz import fuzz

from config.settings import GOOGLE_SERVICE_ACCOUNT_B64, WINE_LIST_TAB
from utils.text_utils import normalize, normalize_producer

logger = logging.getLogger(__name__)

_sheet_client = None
SCOPES = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]

# Fuzzy match threshold (0-100). Lower = more permissive.
PRODUCER_MATCH_THRESHOLD = 75
WINE_MATCH_THRESHOLD = 65

PRODUCERS_TAB = "producers"


def _get_client() -> gspread.Client:
    global _sheet_client
    if _sheet_client is not None:
        return _sheet_client

    if not GOOGLE_SERVICE_ACCOUNT_B64:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_B64 env var is not set")

    decoded = base64.b64decode(GOOGLE_SERVICE_ACCOUNT_B64)
    creds_dict = json.loads(decoded)

    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    _sheet_client = gspread.authorize(creds)
    return _sheet_client


def _fetch_all_wines(sheets_id: str) -> list[dict]:
    """Fetch all rows from the wine_list tab and return as list of dicts."""
    client = _get_client()
    spreadsheet = client.open_by_key(sheets_id)
    worksheet = spreadsheet.worksheet(WINE_LIST_TAB)
    records = worksheet.get_all_records()
    # Filter to only in-stock wines
    return [r for r in records if str(r.get("in_stock", "TRUE")).upper() != "FALSE"]


def lookup_wines(parsed_wines: list[dict], sheets_id: str) -> list[dict]:
    """
    Fuzzy-match a list of parsed wine objects against the given tenant's Google Sheet.

    Args:
        parsed_wines: list of dicts with keys producer, wine_name, vintage, varietal
        sheets_id: Google Sheets ID for this specific tenant (from tenants.json)

    Returns a list of fully-enriched wine records from the sheet.
    If a wine cannot be matched, returns a placeholder record with "Price TBD".
    """
    all_wines = _fetch_all_wines(sheets_id)
    results = []
    seen_keys: set[tuple] = set()

    for req in parsed_wines:
        matches = _find_matches(req, all_wines)
        if not matches:
            # Fallback: producer match failed — search by wine name across all rows
            matches = _fallback_wine_name_search(req, all_wines)
        if matches:
            for match in matches:
                key = (
                    str(match.get("producer_name", "")).lower().strip(),
                    str(match.get("wine_name", "")).lower().strip(),
                    str(match.get("vintage", "")).strip(),
                )
                if key not in seen_keys:
                    seen_keys.add(key)
                    results.append(match)
        else:
            logger.warning("No sheet match found for: %s", req)
            results.append(_placeholder(req))

    return results


def _find_matches(req: dict, all_wines: list[dict]) -> list[dict]:
    """
    Find sheet rows that match the requested wine.
    Returns list of matched rows (may be multiple if producer has several wines
    and no specific wine_name was requested).
    """
    producer_req = normalize_producer(req.get("producer", ""))
    wine_name_req = normalize(req.get("wine_name") or "")
    vintage_req = str(req.get("vintage") or "").strip()
    varietal_req = normalize(req.get("varietal") or "")

    # Score each sheet row
    scored = []
    for row in all_wines:
        candidate = normalize_producer(str(row.get("producer_name", "")))
        producer_score = fuzz.token_set_ratio(producer_req, candidate)
        if producer_score < PRODUCER_MATCH_THRESHOLD:
            continue

        # First-token disambiguation: token_set_ratio can give 100 for producers that
        # share a surname but have different first names (e.g. "Alberto Voerzio" vs
        # "Roberto Voerzio") because the shared token dominates. Explicitly check that
        # the first token of the request matches at least one token in the candidate.
        req_tokens = producer_req.split()
        if len(req_tokens) >= 2:
            candidate_tokens = candidate.split()
            best_first_match = max(
                (fuzz.ratio(req_tokens[0], ct) for ct in candidate_tokens),
                default=0,
            )
            if best_first_match < 80:
                continue  # first name mismatch — wrong producer

        row_score = producer_score

        # Boost for matching wine name
        if wine_name_req:
            wn_score = fuzz.partial_ratio(
                wine_name_req, normalize(str(row.get("wine_name", "")))
            )
            row_score = (producer_score + wn_score) / 2

        # Boost for matching vintage
        if vintage_req and str(row.get("vintage", "")).strip() == vintage_req:
            row_score += 5

        # Boost for matching varietal
        if varietal_req:
            var_score = fuzz.token_set_ratio(
                varietal_req, normalize(str(row.get("varietal", "")))
            )
            if var_score > 70:
                row_score += 3

        scored.append((row_score, row))

    if not scored:
        return []

    scored.sort(key=lambda x: x[0], reverse=True)
    best_score = scored[0][0]

    # Specific wine name given → return single best match
    if wine_name_req:
        if best_score >= WINE_MATCH_THRESHOLD:
            return [scored[0][1]]
        return []  # wine name given but no confident match → placeholder

    # No wine name but varietal given → return single best varietal match
    if varietal_req:
        return [scored[0][1]]

    # Only producer given → return all wines from that producer
    producer_matches = [
        row for score, row in scored
        if fuzz.token_set_ratio(
            producer_req, normalize_producer(str(row.get("producer_name", "")))
        ) >= PRODUCER_MATCH_THRESHOLD
    ]
    return producer_matches


def _fallback_wine_name_search(req: dict, all_wines: list[dict]) -> list[dict]:
    """
    Fallback search when producer matching fails. Searches the request terms
    against both wine_name and producer_name columns across all rows.

    This handles cases where:
      - The user typed a wine name as the producer (e.g. "sassoalloro")
      - The user typed a partial or ambiguous name (e.g. "J&T rose")

    Uses a composite score that rewards matches using MORE of the search terms
    (token_sort_ratio penalizes length mismatches unlike token_set_ratio).
    """
    # Build search string — deduplicate if producer == wine_name (ambiguous input)
    producer_raw = req.get("producer", "").strip()
    wine_raw = req.get("wine_name", "").strip()

    if producer_raw.lower() == wine_raw.lower():
        search_terms = producer_raw
    else:
        search_terms = " ".join(filter(None, [producer_raw, wine_raw])).strip()

    if not search_terms:
        return []

    search_normalized = normalize(search_terms)
    vintage_req = str(req.get("vintage") or "").strip()

    logger.info("Fallback search: '%s' (normalized: '%s')", search_terms, search_normalized)

    scored = []
    for row in all_wines:
        row_wine = normalize(str(row.get("wine_name", "")))
        row_producer = normalize(str(row.get("producer_name", "")))
        row_combined = f"{row_producer} {row_wine}"

        # token_sort_ratio penalizes length differences (prefers closer-length matches)
        wine_score = fuzz.token_sort_ratio(search_normalized, row_wine)
        # token_set_ratio against combined catches partial matches across both columns
        combined_score = fuzz.token_set_ratio(search_normalized, row_combined)

        best = max(wine_score, combined_score)

        # Length-ratio tiebreaker: prefer matches where the candidate covers more of the
        # search terms (avoids "rose" matching "j t rose" over "j t rose" matching "j t rose")
        search_len = len(search_normalized)
        candidate_len = max(len(row_wine), 1)
        length_ratio = min(candidate_len, search_len) / max(candidate_len, search_len)
        # Blend: 90% fuzzy score + 10% length similarity
        best = best * 0.9 + length_ratio * 100 * 0.1

        # Boost for vintage match
        if vintage_req and str(row.get("vintage", "")).strip() == vintage_req:
            best += 5

        if best >= WINE_MATCH_THRESHOLD:
            scored.append((best, row))

    if not scored:
        return []

    scored.sort(key=lambda x: x[0], reverse=True)
    best_match = scored[0]

    logger.info(
        "Fallback wine-name search matched '%s' -> %s / %s (score=%d)",
        search_terms,
        best_match[1].get("producer_name", "?"),
        best_match[1].get("wine_name", "?"),
        best_match[0],
    )

    # Return single best match
    return [best_match[1]]


def _placeholder(req: dict) -> dict:
    """Return a placeholder record for a wine that couldn't be found in the sheet."""
    return {
        "producer_name": req.get("producer", "Unknown Producer"),
        "wine_name": req.get("wine_name") or "Wine",
        "vintage": req.get("vintage") or "NV",
        "appellation": "",
        "varietal": req.get("varietal") or "",
        "bottle_price": None,
        "case_price": None,
        "case_size": 12,
        "bottle_size": "750ml",
        "producer_domain": "",
        "notes_override": "",
        "_not_found": True,
    }


# ── Producers tab: cache verified producer info ─────────────────────────────

_PRODUCER_HEADERS = [
    "producer_name", "summary", "country", "region",
    "logo_cached", "verified_date", "status",
]


def _get_or_create_producers_tab(sheets_id: str) -> gspread.Worksheet:
    """Get the producers tab, creating it with headers if it doesn't exist."""
    client = _get_client()
    spreadsheet = client.open_by_key(sheets_id)
    try:
        ws = spreadsheet.worksheet(PRODUCERS_TAB)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=PRODUCERS_TAB, rows=100, cols=len(_PRODUCER_HEADERS))
        ws.update("A1", [_PRODUCER_HEADERS])
        logger.info("Created '%s' tab in sheet %s", PRODUCERS_TAB, sheets_id)
    return ws


def get_cached_producer(producer_name: str, sheets_id: str) -> dict | None:
    """
    Look up a producer in the producers tab.
    Returns the row as a dict, or None if not found.
    """
    try:
        ws = _get_or_create_producers_tab(sheets_id)
        records = ws.get_all_records()
        name_lower = producer_name.strip().lower()
        for row in records:
            if str(row.get("producer_name", "")).strip().lower() == name_lower:
                return row
        return None
    except Exception as exc:
        logger.warning("Failed to read cached producer '%s': %s", producer_name, exc)
        return None


def save_producer(
    producer_name: str,
    summary: str,
    country: str,
    region: str,
    logo_cached: bool,
    status: str,
    sheets_id: str,
) -> None:
    """
    Upsert a producer row in the producers tab.
    If the producer already exists, update the row. Otherwise, append a new row.
    """
    try:
        ws = _get_or_create_producers_tab(sheets_id)
        records = ws.get_all_records()
        name_lower = producer_name.strip().lower()
        today = date.today().isoformat()

        new_row = [
            producer_name.strip(),
            summary,
            country,
            region,
            "yes" if logo_cached else "no",
            today,
            status,
        ]

        # Check if producer already exists
        for i, row in enumerate(records):
            if str(row.get("producer_name", "")).strip().lower() == name_lower:
                # Update existing row (row index i+2: +1 for header, +1 for 1-based)
                row_num = i + 2
                ws.update(f"A{row_num}", [new_row])
                logger.info("Updated producer '%s' in sheet (row %d)", producer_name, row_num)
                return

        # Append new row
        ws.append_row(new_row, value_input_option="RAW")
        logger.info("Saved new producer '%s' to sheet", producer_name)
    except Exception as exc:
        logger.warning("Failed to save producer '%s' to sheet: %s", producer_name, exc)


# ── Tasting note cache on wine_list tab ─────────────────────────────────────

def get_cached_tasting_note(
    producer_name: str, wine_name: str, vintage: str, sheets_id: str,
) -> tuple[str | None, str | None]:
    """
    Look up a cached tasting note for a specific wine.
    Returns (note, source) or (None, None) if not cached.
    """
    try:
        all_wines = _fetch_all_wines(sheets_id)
        p_lower = producer_name.strip().lower()
        w_lower = wine_name.strip().lower()
        v_str = str(vintage).strip()

        for row in all_wines:
            if (str(row.get("producer_name", "")).strip().lower() == p_lower
                    and str(row.get("wine_name", "")).strip().lower() == w_lower
                    and str(row.get("vintage", "")).strip() == v_str):
                note = str(row.get("cached_tasting_note", "")).strip()
                source = str(row.get("tasting_note_source", "")).strip()
                if note:
                    return note, source or None
                return None, None
        return None, None
    except Exception as exc:
        logger.warning("Failed to read cached tasting note: %s", exc)
        return None, None


def save_tasting_note(
    producer_name: str, wine_name: str, vintage: str,
    note: str, source: str, sheets_id: str,
) -> None:
    """
    Write a tasting note to the cached_tasting_note column on the wine_list tab.
    Creates the columns if they don't exist.
    """
    try:
        client = _get_client()
        spreadsheet = client.open_by_key(sheets_id)
        ws = spreadsheet.worksheet(WINE_LIST_TAB)
        headers = ws.row_values(1)

        # Ensure cached_tasting_note and tasting_note_source columns exist
        note_col = None
        source_col = None

        if "cached_tasting_note" in headers:
            note_col = headers.index("cached_tasting_note") + 1
        else:
            note_col = len(headers) + 1
            ws.update_cell(1, note_col, "cached_tasting_note")
            headers.append("cached_tasting_note")

        if "tasting_note_source" in headers:
            source_col = headers.index("tasting_note_source") + 1
        else:
            source_col = len(headers) + 1
            ws.update_cell(1, source_col, "tasting_note_source")
            headers.append("tasting_note_source")

        # Find the matching row
        all_data = ws.get_all_records()
        p_lower = producer_name.strip().lower()
        w_lower = wine_name.strip().lower()
        v_str = str(vintage).strip()

        for i, row in enumerate(all_data):
            if (str(row.get("producer_name", "")).strip().lower() == p_lower
                    and str(row.get("wine_name", "")).strip().lower() == w_lower
                    and str(row.get("vintage", "")).strip() == v_str):
                row_num = i + 2  # +1 header, +1 for 1-based
                ws.update_cell(row_num, note_col, note)
                ws.update_cell(row_num, source_col, source)
                logger.info("Cached tasting note for %s %s %s (source=%s)",
                           producer_name, wine_name, vintage, source)
                return

        logger.warning("Could not find wine row to cache tasting note: %s %s %s",
                      producer_name, wine_name, vintage)
    except Exception as exc:
        logger.warning("Failed to save tasting note to sheet: %s", exc)
