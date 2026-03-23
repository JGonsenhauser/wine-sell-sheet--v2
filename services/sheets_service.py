"""
Google Sheets service — authenticates via service account and fuzzy-matches
wines from the user's master wine list.
"""

import base64
import json
import logging
import os
import tempfile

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
