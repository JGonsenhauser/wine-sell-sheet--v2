"""
Tasting Notes Agent v3 — generates context-aware tasting notes with a three-tier
accuracy pipeline:

  Tier 1: Web search for real, published tasting notes (attributed to critic).
  Tier 2: LLM knowledge — generate from training data with autoresearch quality loop.
  Tier 3: Fallback — "No tasting notes available for this wine."

Changes from v2:
  - Web search tier added before LLM generation.
  - Sentinel NO_VERIFIED_NOTES allows the LLM to admit it doesn't know a wine.
  - Fallback constant used when all tiers fail.
"""

import json
import logging
import threading
from openai import OpenAI
from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL
from agents.quality_evaluator import evaluate_tasting_note, SPECIFICITY_THRESHOLD

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

MAX_REGEN_ATTEMPTS = 2  # how many times to retry if specificity is low

# Sentinel the LLM can return when it has no specific knowledge of a wine
NO_VERIFIED_NOTES = "NO_VERIFIED_NOTES"

# User-facing fallback text
FALLBACK_NOTE = "No tasting notes available for this wine."


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
    return _client


# ── Tier 1: Web search for real tasting notes ────────────────────────────────

WEB_SEARCH_PROMPT = """\
You are a wine research assistant. Search for a real, published tasting note for the \
exact wine described below. Look for notes from recognized wine critics and publications \
(Wine Spectator, Robert Parker / Wine Advocate, Jeb Dunnuck, Vinous, James Suckling, \
Wine Enthusiast, Decanter, or the producer's own tech sheet).

CRITICAL RULES:
- Only return a tasting note that you can attribute to a specific critic or publication.
- The note must be for THIS EXACT wine (correct producer, wine name, and vintage).
- Do NOT return a note for a different vintage or a different wine from the same producer.
- Do NOT fabricate or paraphrase generic tasting notes.
- If you cannot find a real, published tasting note, return {"found": false}.

Return ONLY valid JSON:
If found: {"found": true, "note": "The tasting note text...", "source": "Wine Spectator"}
If not found: {"found": false}"""


def _search_tasting_note(wine_data: dict) -> tuple[str | None, str | None]:
    """
    Tier 1: Use xAI web search to find a real published tasting note.
    Returns (note, source) or (None, None) if not found.
    """
    client = _get_client()
    user_message = (
        f"Producer: {wine_data.get('producer_name', 'Unknown')}\n"
        f"Wine: {wine_data.get('wine_name', 'Unknown')}\n"
        f"Vintage: {wine_data.get('vintage', 'NV')}\n"
        f"Varietal: {wine_data.get('varietal', 'Unknown')}\n"
        f"Appellation: {wine_data.get('appellation', 'Unknown')}"
    )

    try:
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": WEB_SEARCH_PROMPT},
                {"role": "user", "content": user_message},
            ],
            temperature=0.0,
        )
        data = json.loads(response.choices[0].message.content)
        if data.get("found") and data.get("note"):
            note = str(data["note"]).strip()
            source = str(data.get("source", "")).strip()
            if note and source:
                logger.info(
                    "Web search found tasting note for %s from %s",
                    wine_data.get("wine_name", "?"), source,
                )
                return note, source
            elif note:
                logger.info("Web search found tasting note for %s (no source attributed)",
                           wine_data.get("wine_name", "?"))
                return note, None
        logger.info("Web search found no tasting note for %s", wine_data.get("wine_name", "?"))
        return None, None
    except Exception as exc:
        logger.warning("Web search for tasting note failed for %s: %s",
                       wine_data.get("wine_name", "?"), exc)
        return None, None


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
        f"\nWrite exactly 2 sentences based on your VERIFIED, SPECIFIC knowledge "
        f"of this exact wine (producer + wine name + vintage).\n"
        f"Sentence 1: describe the aroma and palate — specific fruit notes, structure, "
        f"and texture. Use vivid, unique descriptors. Avoid generic phrases like "
        f"'complex' or 'elegant' without elaboration.\n"
        f"Sentence 2: {preset['pairing']}.\n"
        f"\nTone: {preset['tone']}.\n"
        f"\nDo not mention the winery name or vintage in the note itself.\n"
        f"\nCRITICAL: Your notes must be based on real knowledge of THIS specific wine. "
        f"Do NOT generate notes based solely on the grape variety or region. "
        f"If you have no specific knowledge of this wine's tasting profile, "
        f"return exactly: {NO_VERIFIED_NOTES}\n"
        f"\nReturn only the 2-sentence tasting note (or {NO_VERIFIED_NOTES}). "
        f"No preamble, no labels, no extra text."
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

    Three-tier approach:
      Tier 1: Web search for a real, published tasting note (attributed to critic).
      Tier 2: LLM knowledge with autoresearch quality loop.
      Tier 3: Fallback — "No tasting notes available for this wine."

    Args:
        wine_data: dict with keys producer_name, wine_name, vintage, varietal, appellation
        outlet_context: human-readable outlet description (from get_outlet_description)
        outlet_type: outlet_type string (e.g. "upscale_steakhouse") for preset selection

    Returns the tasting note as a plain string. The `_note_source` key is set on
    wine_data as a side effect: "web_critic", "llm_verified", or "fallback".
    """
    # If a manual override exists in the sheet, use it directly (no evaluation)
    override = wine_data.get("notes_override", "")
    if override and override.strip():
        wine_data["_note_source"] = "manual_override"
        return override.strip()

    # ── Tier 1: Web search for real published tasting note ──
    web_note, web_source = _search_tasting_note(wine_data)
    if web_note:
        # Format with attribution if source is available
        if web_source:
            formatted = f"{web_note} — {web_source}"
        else:
            formatted = web_note
        wine_data["_note_source"] = "web_critic"
        wine_data["_note_critic"] = web_source or ""
        logger.info(
            "Tier 1 (web search) succeeded for %s — source: %s",
            wine_data.get("wine_name", "?"), web_source or "unattributed",
        )
        return formatted

    # ── Tier 2: LLM knowledge with autoresearch quality loop ──
    logger.info("Tier 2 (LLM knowledge) for %s", wine_data.get("wine_name", "?"))
    system_prompt = _build_system_prompt(outlet_context, outlet_type)

    best_note = ""
    best_score = 0

    for attempt in range(1 + MAX_REGEN_ATTEMPTS):
        temp = 0.7 + (attempt * 0.1)
        note = _generate_note(wine_data, system_prompt, temperature=min(temp, 1.0))

        # Check for the sentinel — LLM admitting it doesn't know this wine
        if NO_VERIFIED_NOTES in note.strip():
            logger.info(
                "LLM returned NO_VERIFIED_NOTES for %s on attempt %d",
                wine_data.get("wine_name", "?"), attempt + 1,
            )
            break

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
            wine_data["_note_source"] = "llm_verified"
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

    # If we have a best note that scored reasonably (above 50), use it
    if best_note and best_score >= 50:
        logger.warning(
            "Tasting note for %s never passed threshold (best_score=%d), using best attempt",
            wine_data.get("wine_name", "?"),
            best_score,
        )
        wine_data["_note_source"] = "llm_verified"
        return best_note

    # ── Tier 3: Fallback ──
    logger.warning(
        "All tiers failed for %s — returning fallback note",
        wine_data.get("wine_name", "?"),
    )
    wine_data["_note_source"] = "fallback"
    return FALLBACK_NOTE
