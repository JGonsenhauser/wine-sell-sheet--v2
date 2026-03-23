"""
Outlet Research Agent — researches a target restaurant/bar/retailer to build a
structured profile that shapes every downstream step (tasting note tone,
wine ordering, food pairings).

Uses xAI/Grok with web-search grounding when available.  Falls back to the
model's training knowledge if search is not enabled on the account.

Results are cached to `assets/outlets/{slug}.json` and persist indefinitely
(cache is keyed on the normalised outlet name).

Two-stage approach (mirrors producer_profile_agent):
  Stage 1  — Generate a structured outlet profile (JSON).
  Stage 2  — Fact-check the profile; remove any claims the model isn't
             confident about.
"""

import json
import logging
import os
import re
import threading

from openai import OpenAI
from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
    return _client


def _slug(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "_", s)
    return s[:60]


def _cache_path(outlet_name: str) -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    return os.path.join(root, "assets", "outlets", f"{_slug(outlet_name)}.json")


# ── Stage 1: Generate outlet profile ─────────────────────────────────────────

GENERATE_SYSTEM_PROMPT = """\
You are a wine industry research specialist.  Given a restaurant, bar, hotel,
or retail outlet name, produce a structured JSON profile that a wine sales
representative would use to tailor a sell sheet.

Be specific and factual.  Do NOT fabricate details you are not confident about.
Omit any field you are uncertain of rather than guessing.

Return ONLY valid JSON in exactly this structure (all fields are strings or
arrays of strings unless noted):

{
  "outlet_name": "The Capital Grille",
  "outlet_type": "upscale_steakhouse",
  "cuisine_focus": "American steakhouse",
  "price_tier": "high",
  "avg_bottle_price_range": [60, 200],
  "wine_program_style": "napa_heavy_cab_focused",
  "location_count": 60,
  "ownership": "Darden Restaurants",
  "key_wine_categories": ["Napa Cabernet", "California Chardonnay", "Burgundy"],
  "typical_buyer_title": "Beverage Director",
  "notes": "Corporate wine list managed centrally; focus on recognizable labels"
}

outlet_type should be one of:
  upscale_steakhouse | fine_dining | casual_dining | wine_bar | cocktail_bar |
  hotel_restaurant | resort | retail_wine_shop | grocery | nightclub |
  fast_casual | catering | country_club | unknown

price_tier should be one of:  low | mid | high | ultra

avg_bottle_price_range: [min, max] in USD — the typical range of bottle prices
on their wine list.  If unknown, use [0, 0].

wine_program_style: a short free-text descriptor like "eclectic_global",
"napa_focused", "italian_heavy", "by_the_glass_driven", etc.

If you cannot identify the outlet at all, return:
{"outlet_name": "<name>", "outlet_type": "unknown", "notes": "Unrecognised outlet"}
"""


def _generate_profile(outlet_name: str) -> dict:
    """Stage 1: ask the LLM for a structured outlet profile."""
    client = _get_client()
    response = client.chat.completions.create(
        model=XAI_MODEL,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": GENERATE_SYSTEM_PROMPT},
            {"role": "user", "content": outlet_name},
        ],
        temperature=0.1,
    )
    data = json.loads(response.choices[0].message.content)
    return data if isinstance(data, dict) else {}


# ── Stage 2: Fact-check ──────────────────────────────────────────────────────

VERIFY_SYSTEM_PROMPT = """\
You are a strict fact-checker for restaurant and retail outlet data.
You will receive an outlet name and a JSON profile describing it.

Assess whether each claim is factually accurate based on your knowledge.
Remove any fabricated details — wrong ownership, incorrect cuisine type,
made-up location counts, or unverifiable claims.  Keep the same JSON
structure but set uncertain fields to null or remove them.

Return ONLY valid JSON with the same keys.
If nothing is reliable, return {"outlet_name": "<name>", "outlet_type": "unknown"}."""


def _verify_profile(outlet_name: str, profile: dict) -> dict:
    """Stage 2: fact-check the generated profile, keeping only confident claims."""
    client = _get_client()
    user_message = (
        f"Outlet: {outlet_name}\n\n"
        f"Profile to verify:\n{json.dumps(profile, indent=2)}"
    )
    response = client.chat.completions.create(
        model=XAI_MODEL,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": VERIFY_SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        temperature=0.0,
    )
    data = json.loads(response.choices[0].message.content)
    return data if isinstance(data, dict) else {"outlet_type": "unknown"}


# ── Public API ────────────────────────────────────────────────────────────────

def research_outlet(outlet_name: str) -> dict:
    """
    Return a structured outlet profile dict.

    Checks local cache first.  On miss, runs two-stage LLM generation +
    verification and caches the result.

    Returns a dict with at minimum {"outlet_name", "outlet_type"}.
    Returns {"outlet_type": "unknown"} on any failure (never raises).
    """
    empty = {"outlet_name": outlet_name, "outlet_type": "unknown"}

    if not outlet_name or not outlet_name.strip():
        return empty

    path = _cache_path(outlet_name)

    # ── Cache hit ──
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            logger.info("Using cached outlet profile for '%s'", outlet_name)
            return cached
        except Exception as exc:
            logger.warning("Failed to read cached outlet profile for '%s': %s", outlet_name, exc)

    # ── Cache miss: generate + verify ──
    try:
        logger.info("Researching outlet '%s'", outlet_name)
        raw_profile = _generate_profile(outlet_name)

        if not raw_profile or raw_profile.get("outlet_type") == "unknown":
            logger.warning("Stage 1 returned unknown/empty for '%s'", outlet_name)
            return raw_profile or empty

        verified = _verify_profile(outlet_name, raw_profile)

        # Persist to cache
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(verified, f, indent=2)
        logger.info("Cached outlet profile for '%s'", outlet_name)

        return verified

    except Exception as exc:
        logger.warning("Outlet research failed for '%s': %s", outlet_name, exc)
        return empty


def get_outlet_description(profile: dict) -> str:
    """
    Return a human-readable one-liner describing the outlet for use in
    downstream prompts (e.g. tasting note generation).

    Example: "The Capital Grille — an upscale steakhouse (high price tier)
              with a Napa-heavy, cab-focused wine program"
    """
    name = profile.get("outlet_name", "Unknown outlet")
    otype = (profile.get("outlet_type") or "restaurant").replace("_", " ")
    tier = profile.get("price_tier", "")
    style = (profile.get("wine_program_style") or "").replace("_", " ")
    cuisine = profile.get("cuisine_focus", "")

    parts = [name, "—"]
    desc = f"a {otype}"
    if cuisine:
        desc = f"a {cuisine} ({otype})"
    if tier:
        desc += f", {tier} price tier"
    parts.append(desc)
    if style:
        parts.append(f"with a {style} wine program")

    return " ".join(parts)
