"""
Parser Agent v2 — converts raw email body text into a structured wine list,
sheet type, and (optionally) a target outlet name.

Changes from v1:
  - Extracts outlet_name from the email (e.g. "for The Capital Grille")
  - Supports new sheet types: btg_proposal, seasonal, competitive, portfolio_overview
  - Passes outlet context to downstream agents

Uses xAI/Grok with JSON response mode to guarantee valid output.
"""

import json
import logging
import threading
from openai import OpenAI
from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

# All valid sheet types (v2 expanded)
VALID_SHEET_TYPES = {
    "single_producer",
    "multi_producer",
    "wine_event",
    "btg_proposal",
    "seasonal",
    "competitive",
    "portfolio_overview",
    "unknown",
}


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
    return _client


SYSTEM_PROMPT = """\
You are a wine list parser for a wine distributor sell sheet agent.
Extract a structured list of wine requests from the user's email message.

For each wine mentioned, extract:
- producer: the winery or producer name (required)
- wine_name: the specific wine name, tier, or label. IMPORTANT: if a rep writes
  "Producer Grape" (e.g., "Rodaro Sauvignon", "Cage Pinot Noir"), the grape IS
  the wine_name — set wine_name to that grape/label. Only set wine_name to null
  if truly no wine was specified, just a producer alone.
- vintage: the year if mentioned (null if not specified)
- varietal: the grape variety if mentioned (null if not specified)

AMBIGUOUS INPUT: If the input could be EITHER a wine name or a producer name
(e.g. "sassoalloro", "J&T rose"), set BOTH producer AND wine_name to the same
value. This allows the matching system to search both columns. Examples:
  "sassoalloro" → {"producer": "sassoalloro", "wine_name": "sassoalloro"}
  "J&T rose" → {"producer": "J&T rose", "wine_name": "J&T rose"}

Also extract:
- outlet_name: if the rep mentions a specific restaurant, bar, hotel, or retail
  account (e.g. "for The Capital Grille", "for Carbone", "for Total Wine"),
  extract the outlet name. Set to null if no outlet is mentioned.

Determine the sheet_type using these rules IN ORDER:
1. "btg_proposal" — if the user mentions "by the glass", "BTG", "glass pour",
   "glass program", "by-the-glass"
2. "wine_event" — if the user mentions event keywords: event sheet, event order,
   wine event, pour list, tasting event, event list
3. "seasonal" — if the user mentions seasonal/themed keywords: summer, winter,
   holiday, new arrivals, seasonal, spring, fall collection
4. "competitive" — if the user mentions comparison keywords: compare, versus,
   alternative to, compete with, up against, switch from
5. "portfolio_overview" — if the user asks for "full portfolio", "everything we
   carry", "complete lineup", "all wines"
6. "single_producer" — if all wines are from the SAME producer/winery
7. "multi_producer" — if wines are from 2+ DIFFERENT producers/wineries
8. "unknown" — if no wines can be identified

Return ONLY valid JSON in exactly this structure:
{
  "sheet_type": "single_producer",
  "outlet_name": "The Capital Grille",
  "wines": [
    {
      "producer": "string",
      "wine_name": "string or null",
      "vintage": "string or null",
      "varietal": "string or null"
    }
  ]
}

If no outlet is mentioned, set outlet_name to null.
If you cannot identify any wines, return:
{"sheet_type": "unknown", "outlet_name": null, "wines": []}"""


def parse_wine_request(email_body: str) -> dict:
    """
    Parse unstructured email text into a structured wine list + sheet type +
    optional outlet name.

    Returns dict with keys:
        sheet_type: one of VALID_SHEET_TYPES
        outlet_name: str or None
        wines: list of dicts with keys producer, wine_name, vintage, varietal
    """
    client = _get_client()

    for attempt in range(2):
        try:
            response = client.chat.completions.create(
                model=XAI_MODEL,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": email_body},
                ],
                temperature=0.1,
            )
            raw = response.choices[0].message.content
            data = json.loads(raw)

            # Ensure outlet_name key exists (backwards compat)
            if "outlet_name" not in data:
                data["outlet_name"] = None

            if _validate(data):
                logger.info(
                    "Parsed %d wine(s), sheet_type=%s, outlet=%s",
                    len(data["wines"]),
                    data["sheet_type"],
                    data.get("outlet_name") or "none",
                )
                return data

            if attempt == 0:
                logger.warning("Parser response failed validation, retrying")
                email_body = (
                    email_body
                    + "\n\nIMPORTANT: Your previous response did not match the required JSON schema. "
                    "Return ONLY the JSON object as specified."
                )
        except (json.JSONDecodeError, KeyError) as exc:
            logger.warning("Parser attempt %d failed: %s", attempt + 1, exc)
            if attempt == 1:
                raise ValueError(f"Parser agent failed after 2 attempts: {exc}") from exc

    raise ValueError("Parser agent produced invalid output after 2 attempts")


def _validate(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    if "sheet_type" not in data or "wines" not in data:
        return False
    if data["sheet_type"] not in VALID_SHEET_TYPES:
        return False
    if not isinstance(data["wines"], list):
        return False
    for wine in data["wines"]:
        if not isinstance(wine, dict):
            return False
        if "producer" not in wine:
            return False
    return True
