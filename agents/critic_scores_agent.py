"""
Critic Scores Agent — retrieves known critic scores for a wine from xAI's training data.
Only returns scores the model is confident about. Never fabricates.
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


SYSTEM_PROMPT = """You are a wine information specialist with knowledge of professional critic scores.
Provide known critic scores for the wine described.

Return ONLY valid JSON. If you are not highly confident a score exists and is accurate, omit it entirely.
Do NOT fabricate or estimate scores. Only include scores you have strong knowledge of.

CRITICAL: If you are not certain this producer and wine actually exist, return {"scores": []}.
Do NOT invent scores for wines you don't recognize.

Return this exact structure:
{
  "scores": [
    {
      "critic": "Wine Spectator",
      "score": 96,
      "vintage": "2021"
    }
  ]
}

Recognized critic names to use (use exactly these strings):
- "Wine Spectator"
- "Robert Parker / Wine Advocate"
- "Jeb Dunnuck"
- "Vinous"
- "James Suckling"
- "Wine Enthusiast"
- "Decanter"

If no reliable scores are known, return: {"scores": []}"""


def get_critic_scores(wine_data: dict) -> list:
    """
    Retrieve known critic scores for the given wine.

    wine_data keys used: producer_name, wine_name, vintage
    Returns a list of score dicts: [{critic, score, vintage}, ...]
    Empty list if none are known.
    """
    client = _get_client()

    user_message = (
        f"Producer: {wine_data.get('producer_name', 'Unknown')}\n"
        f"Wine: {wine_data.get('wine_name', 'Unknown')}\n"
        f"Vintage: {wine_data.get('vintage', 'NV')}\n"
        f"Varietal: {wine_data.get('varietal', '')}\n"
        f"Appellation: {wine_data.get('appellation', '')}"
    )

    try:
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_message},
            ],
            temperature=0.0,
        )
        raw = response.choices[0].message.content
        data = json.loads(raw)
        scores = data.get("scores", [])
        logger.info(
            "Found %d critic score(s) for %s", len(scores), wine_data.get("wine_name")
        )
        return scores
    except (json.JSONDecodeError, KeyError) as exc:
        logger.warning("Critic scores agent failed for %s: %s", wine_data.get("wine_name"), exc)
        return []
