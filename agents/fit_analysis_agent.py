"""
Fit Analysis Agent — evaluates how well each submitted wine matches the
target outlet and returns a fit score + reasoning for each.

This module does NOT remove wines from the sheet (all submitted wines always
appear). Instead it:
  1. Assigns a fit_score (0-100) to each wine based on the outlet profile.
  2. Provides a short fit_reason string explaining the match quality.
  3. Suggests an optimal ordering of wines for the sheet (best-fit first).

The orchestrator uses fit_score to reorder wines and (optionally) adjust
emphasis in the tasting notes.
"""

import json
import logging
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


SYSTEM_PROMPT = """\
You are a wine sales strategist. Given a target outlet profile and a list of
wines, evaluate how well each wine fits this specific account.

Consider:
- Price alignment: does the wine's bottle price fit the outlet's typical range?
- Style match: does the varietal/region match the outlet's wine program style?
- Brand recognition: is this a well-known producer that fits the outlet's tier?
- Category gap: does this wine fill a gap in what the outlet likely pours?

For EACH wine, return:
- fit_score: 0-100 (100 = perfect fit)
- fit_reason: one sentence explaining why it does or doesn't fit
- emphasis: "high" | "standard" | "low" — how prominently it should appear

Also return a suggested_order: array of indices (0-based) representing the
optimal ordering of wines on the sell sheet (best-fit first, within color
groupings when possible).

Return ONLY valid JSON:
{
  "analyses": [
    {
      "index": 0,
      "fit_score": 85,
      "fit_reason": "Napa Cab at $55 bottle aligns with their steakhouse program",
      "emphasis": "high"
    }
  ],
  "suggested_order": [0, 2, 1, 3]
}

If the outlet is unknown, assign all wines fit_score=50, emphasis="standard",
and keep original order."""


def analyze_fit(wines: list[dict], outlet_profile: dict) -> list[dict]:
    """
    Evaluate each wine's fit against the outlet profile.

    Args:
        wines: list of wine dicts from the Google Sheet (must have producer_name,
               wine_name, varietal, bottle_price, appellation at minimum)
        outlet_profile: dict from outlet_research_agent.research_outlet()

    Returns:
        The same wine list with three new keys added to each wine dict:
          - fit_score (int 0-100)
          - fit_reason (str)
          - emphasis ("high" | "standard" | "low")
        Wines are reordered by the model's suggested ordering.
    """
    # If outlet is unknown, skip analysis — return wines as-is with defaults
    if not outlet_profile or outlet_profile.get("outlet_type") == "unknown":
        for wine in wines:
            wine["fit_score"] = 50
            wine["fit_reason"] = ""
            wine["emphasis"] = "standard"
        return wines

    client = _get_client()

    # Build a compact wine summary for the prompt
    wine_summaries = []
    for i, w in enumerate(wines):
        try:
            price = f"${float(w.get('bottle_price', 0)):,.2f}" if w.get("bottle_price") else "unknown"
        except (ValueError, TypeError):
            price = "unknown"
        wine_summaries.append(
            f"[{i}] {w.get('producer_name', '?')} — {w.get('wine_name', '?')} "
            f"({w.get('varietal', '?')}, {w.get('appellation', '?')}, {price})"
        )

    user_message = (
        f"OUTLET PROFILE:\n{json.dumps(outlet_profile, indent=2)}\n\n"
        f"WINES TO EVALUATE:\n" + "\n".join(wine_summaries)
    )

    try:
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            temperature=0.1,
        )
        data = json.loads(response.choices[0].message.content)
        analyses = data.get("analyses", [])
        suggested_order = data.get("suggested_order", list(range(len(wines))))

        # Apply fit data to each wine
        analysis_map = {a["index"]: a for a in analyses if "index" in a}
        for i, wine in enumerate(wines):
            a = analysis_map.get(i, {})
            wine["fit_score"] = a.get("fit_score", 50)
            wine["fit_reason"] = a.get("fit_reason", "")
            wine["emphasis"] = a.get("emphasis", "standard")

        # Reorder wines by suggested_order (with bounds checking)
        if suggested_order and len(suggested_order) == len(wines):
            try:
                reordered = [wines[i] for i in suggested_order if 0 <= i < len(wines)]
                if len(reordered) == len(wines):
                    wines = reordered
            except (IndexError, TypeError):
                pass  # keep original order on any error

        logger.info(
            "Fit analysis complete: %d wines, avg_score=%.0f",
            len(wines),
            sum(w.get("fit_score", 50) for w in wines) / max(len(wines), 1),
        )
        return wines

    except Exception as exc:
        logger.warning("Fit analysis failed: %s — using defaults", exc)
        for wine in wines:
            wine["fit_score"] = 50
            wine["fit_reason"] = ""
            wine["emphasis"] = "standard"
        return wines
