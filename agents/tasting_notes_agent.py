"""
Tasting Notes Agent v2 — generates context-aware tasting notes that adapt to
the target outlet type.

Changes from v1:
  - Accepts an outlet_context string that shapes the tone, food pairings, and
    vocabulary of each tasting note.
  - Uses the autoresearch pattern: generate → evaluate specificity → re-generate
    if below threshold (up to MAX_REGEN_ATTEMPTS times).
  - Pairing suggestions match the outlet's cuisine (steakhouse → steak cuts,
    wine bar → by-the-glass occasions, retail → everyday occasions).
"""

import logging
import threading
from openai import OpenAI
from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL
from agents.quality_evaluator import evaluate_tasting_note, SPECIFICITY_THRESHOLD

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

MAX_REGEN_ATTEMPTS = 2  # how many times to retry if specificity is low


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
    return _client


# ── Tone/pairing presets by outlet type ──────────────────────────────────────

_OUTLET_PRESETS = {
    "upscale_steakhouse": {
        "pairing": "describe the finish and pair with a specific cut of steak or grilled protein",
        "tone": "confident and bold — this wine needs to sell itself alongside premium steaks",
    },
    "fine_dining": {
        "pairing": "describe the finish and suggest a specific plated dish pairing",
        "tone": "sophisticated and precise — the buyer expects technical accuracy",
    },
    "casual_dining": {
        "pairing": "describe the finish and suggest an approachable food pairing",
        "tone": "warm and inviting — make the wine feel accessible to a broad audience",
    },
    "wine_bar": {
        "pairing": "describe the finish and suggest a by-the-glass occasion or charcuterie pairing",
        "tone": "exploratory and intriguing — make the buyer want to discover this wine",
    },
    "cocktail_bar": {
        "pairing": "describe the finish and how it stands out as a wine option at a cocktail-focused venue",
        "tone": "concise and punchy — the buyer is wine-curious but not wine-obsessed",
    },
    "hotel_restaurant": {
        "pairing": "describe the finish and suggest a pairing for a hotel dining experience",
        "tone": "polished and versatile — the wine list serves diverse guests",
    },
    "retail_wine_shop": {
        "pairing": "describe the finish and suggest an everyday occasion for a retail customer",
        "tone": "approachable — the end consumer picks this off a shelf",
    },
    "grocery": {
        "pairing": "describe the finish and suggest a simple weeknight dinner pairing",
        "tone": "straightforward and value-focused — highlight broad appeal",
    },
    "country_club": {
        "pairing": "describe the finish and suggest a pairing for a club dining or social event",
        "tone": "refined but relaxed — members want quality without pretension",
    },
}

_DEFAULT_PRESET = {
    "pairing": "describe the finish and suggest a food pairing",
    "tone": "professional and evocative — write for a knowledgeable wine buyer",
}


def _get_preset(outlet_type: str) -> dict:
    return _OUTLET_PRESETS.get(outlet_type, _DEFAULT_PRESET)


# ── System prompt builder ────────────────────────────────────────────────────

def _build_system_prompt(outlet_context: str | None, outlet_type: str | None) -> str:
    preset = _get_preset(outlet_type or "")

    base = (
        "You are a professional sommelier writing concise tasting notes for a "
        "wine distributor sell sheet.\n"
    )

    if outlet_context:
        base += f"\nThis sell sheet is being prepared for: {outlet_context}\n"

    base += (
        f"\nWrite exactly 2 sentences.\n"
        f"Sentence 1: describe the aroma and palate — specific fruit notes, structure, "
        f"and texture. Use vivid, unique descriptors. Avoid generic phrases like "
        f"'complex' or 'elegant' without elaboration.\n"
        f"Sentence 2: {preset['pairing']}.\n"
        f"\nTone: {preset['tone']}.\n"
        f"\nDo not mention the winery name or vintage in the note itself.\n"
        f"Return only the 2-sentence tasting note. No preamble, no labels, no extra text."
    )

    return base


# ── Core generation ──────────────────────────────────────────────────────────

def _generate_note(wine_data: dict, system_prompt: str, temperature: float = 0.7) -> str:
    client = _get_client()

    user_message = (
        f"Producer: {wine_data.get('producer_name', 'Unknown')}\n"
        f"Wine: {wine_data.get('wine_name', 'Unknown')}\n"
        f"Vintage: {wine_data.get('vintage', 'NV')}\n"
        f"Varietal: {wine_data.get('varietal', 'Unknown')}\n"
        f"Appellation: {wine_data.get('appellation', 'Unknown')}"
    )

    response = client.chat.completions.create(
        model=XAI_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
        temperature=temperature,
    )

    return response.choices[0].message.content.strip()


# ── Public API ───────────────────────────────────────────────────────────────

def generate_tasting_note(
    wine_data: dict,
    outlet_context: str | None = None,
    outlet_type: str | None = None,
) -> str:
    """
    Generate a 2-sentence professional tasting note for the given wine,
    adapted to the target outlet context.

    Uses the autoresearch self-check: if the initial note scores below
    the specificity threshold, it is re-generated with a stronger prompt
    (up to MAX_REGEN_ATTEMPTS times).

    Args:
        wine_data: dict with keys producer_name, wine_name, vintage, varietal, appellation
        outlet_context: human-readable outlet description (from get_outlet_description)
        outlet_type: outlet_type string (e.g. "upscale_steakhouse") for preset selection

    Returns the tasting note as a plain string.
    """
    # If a manual override exists in the sheet, use it directly (no evaluation)
    override = wine_data.get("notes_override", "")
    if override and override.strip():
        return override.strip()

    system_prompt = _build_system_prompt(outlet_context, outlet_type)

    # ── Generate → Evaluate → Re-generate loop ──
    best_note = ""
    best_score = 0

    for attempt in range(1 + MAX_REGEN_ATTEMPTS):
        temp = 0.7 + (attempt * 0.1)
        note = _generate_note(wine_data, system_prompt, temperature=min(temp, 1.0))

        if attempt == 0:
            best_note = note

        eval_result = evaluate_tasting_note(note, wine_data)
        score = eval_result.get("score", 50)

        if score > best_score:
            best_score = score
            best_note = note

        if eval_result.get("pass", True):
            logger.info(
                "Tasting note for %s passed (score=%d, attempt=%d)",
                wine_data.get("wine_name", "?"),
                score,
                attempt + 1,
            )
            return note

        if attempt < MAX_REGEN_ATTEMPTS:
            logger.info(
                "Tasting note for %s scored %d (below %d), re-generating (attempt %d/%d)",
                wine_data.get("wine_name", "?"),
                score,
                SPECIFICITY_THRESHOLD,
                attempt + 2,
                1 + MAX_REGEN_ATTEMPTS,
            )
            issues = eval_result.get("issues", [])
            if issues:
                system_prompt += (
                    f"\n\nYour previous note was too generic. Specific issues: "
                    f"{', '.join(issues)}. "
                    f"Be MORE specific and vivid this time. Use unique, unexpected "
                    f"descriptors that distinguish this exact wine."
                )

    logger.warning(
        "Tasting note for %s never passed threshold (best_score=%d), using best attempt",
        wine_data.get("wine_name", "?"),
        best_score,
    )
    return best_note
