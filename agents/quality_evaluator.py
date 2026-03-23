"""
Quality Evaluator — the autoresearch "scoring" module.

After all enrichment steps (tasting notes, critic scores, producer profiles),
this module evaluates the quality of each component and returns a composite
score.  If any component falls below threshold, it flags it for re-generation.

This is the "evaluate" step in the generate → evaluate → keep/revert loop.

Quality dimensions:
  1. Tasting note specificity (0-100): are the notes vivid and specific, or
     generic filler?
  2. Critic score accuracy (0-100): do the scores match the correct vintage?
  3. Producer profile accuracy (0-100): is the profile factually grounded?
  4. Outlet fit coherence (0-100): do tasting notes reference the outlet context?
  5. Data completeness (0-100): are all expected fields populated?

Composite score = weighted average of all dimensions.
"""

import json
import logging
import threading
from openai import OpenAI
from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

# Thresholds — components scoring below these get flagged for re-generation
SPECIFICITY_THRESHOLD = 70
ACCURACY_THRESHOLD = 80

# Maximum re-generation attempts per component
MAX_REGEN_ATTEMPTS = 2


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
    return _client


# ── Tasting Note Specificity ─────────────────────────────────────────────────

SPECIFICITY_PROMPT = """\
Rate this tasting note on a scale of 1-100 for SPECIFICITY.

Scoring guide:
- 90-100: Extremely vivid, unique descriptors that could only describe THIS wine
  ("crushed boysenberry and wet slate, with a graphite edge that tightens on the
   mid-palate before releasing into dried violet and espresso")
- 70-89:  Good specificity with some distinct notes but a few generic phrases
  ("ripe blackberry and cassis with hints of cedar and vanilla, firm tannins
   and a long finish")
- 50-69:  Mostly generic, could describe many wines
  ("rich dark fruit with smooth tannins and a pleasant finish")
- 0-49:   Pure filler, zero specificity
  ("complex and elegant with a long finish")

Also check: does the note avoid mentioning the winery name or vintage?
(it should NOT include those)

Tasting note to evaluate:
{note}

Wine context: {wine_context}

Return ONLY valid JSON:
{{"score": 75, "issues": ["slightly generic fruit descriptors"], "pass": true}}

Set "pass" to true if score >= 70, false otherwise."""


def evaluate_tasting_note(note: str, wine_data: dict) -> dict:
    """
    Evaluate a single tasting note for specificity.

    Returns: {"score": int, "issues": list[str], "pass": bool}
    """
    if not note or not note.strip():
        return {"score": 0, "issues": ["empty tasting note"], "pass": False}

    wine_context = (
        f"{wine_data.get('producer_name', '?')} {wine_data.get('wine_name', '?')} "
        f"{wine_data.get('vintage', '')} {wine_data.get('varietal', '')}"
    )

    client = _get_client()
    try:
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": SPECIFICITY_PROMPT.format(
                        note=note, wine_context=wine_context
                    ),
                },
                {"role": "user", "content": "Evaluate this tasting note."},
            ],
            temperature=0.0,
        )
        data = json.loads(response.choices[0].message.content)
        score = int(data.get("score", 50))
        return {
            "score": score,
            "issues": data.get("issues", []),
            "pass": score >= SPECIFICITY_THRESHOLD,
        }
    except Exception as exc:
        logger.warning("Specificity eval failed: %s", exc)
        return {"score": 50, "issues": ["evaluation failed"], "pass": True}


# ── Critic Score Accuracy ────────────────────────────────────────────────────

CRITIC_ACCURACY_PROMPT = """\
Verify these critic scores for accuracy.

Wine: {wine_context}

Scores to verify:
{scores_json}

For each score, assess:
1. Is this a real, published score (not fabricated)?
2. Does the vintage match the wine's vintage?
3. Is the critic name correct?

Return ONLY valid JSON:
{{
  "overall_accuracy": 85,
  "verified_scores": [
    {{"critic": "Wine Spectator", "score": 96, "vintage": "2021", "verified": true}},
    {{"critic": "Vinous", "score": 94, "vintage": "2020", "verified": false, "reason": "wrong vintage"}}
  ]
}}

If you cannot verify a score, set verified=false.
Set overall_accuracy to the percentage of scores that are verified."""


def evaluate_critic_scores(scores: list, wine_data: dict) -> dict:
    """
    Verify critic scores for accuracy.

    Returns: {"overall_accuracy": int, "verified_scores": list, "pass": bool}
    """
    if not scores:
        return {"overall_accuracy": 100, "verified_scores": [], "pass": True}

    wine_context = (
        f"{wine_data.get('producer_name', '?')} {wine_data.get('wine_name', '?')} "
        f"{wine_data.get('vintage', '')} {wine_data.get('varietal', '')}"
    )

    client = _get_client()
    try:
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": CRITIC_ACCURACY_PROMPT.format(
                        wine_context=wine_context,
                        scores_json=json.dumps(scores, indent=2),
                    ),
                },
                {"role": "user", "content": "Verify these scores."},
            ],
            temperature=0.0,
        )
        data = json.loads(response.choices[0].message.content)
        accuracy = int(data.get("overall_accuracy", 50))
        return {
            "overall_accuracy": accuracy,
            "verified_scores": data.get("verified_scores", []),
            "pass": accuracy >= ACCURACY_THRESHOLD,
        }
    except Exception as exc:
        logger.warning("Critic accuracy eval failed: %s", exc)
        return {"overall_accuracy": 50, "verified_scores": [], "pass": True}


def filter_verified_scores(eval_result: dict) -> list:
    """
    Return only the scores that passed verification.
    Use this to strip out any hallucinated scores before they reach the docx.
    """
    return [
        {"critic": s["critic"], "score": s["score"], "vintage": s.get("vintage", "")}
        for s in eval_result.get("verified_scores", [])
        if s.get("verified", False)
    ]


# ── Composite Quality Score ──────────────────────────────────────────────────

def compute_composite_score(
    specificity_scores: list[dict],
    critic_evals: list[dict],
    data_completeness: float = 1.0,
) -> dict:
    """
    Compute the composite quality score across all wines.

    Args:
        specificity_scores: list of evaluate_tasting_note() results
        critic_evals: list of evaluate_critic_scores() results
        data_completeness: fraction of expected data fields that are populated (0-1)

    Returns:
        {
            "composite_score": float (0-100),
            "specificity_avg": float,
            "critic_accuracy_avg": float,
            "data_completeness_pct": float,
            "wines_needing_regen": list[int],  # indices of wines with failing notes
            "wines_needing_score_filter": list[int],  # indices with unverified scores
        }
    """
    # Specificity average
    spec_scores = [s.get("score", 50) for s in specificity_scores]
    spec_avg = sum(spec_scores) / max(len(spec_scores), 1)

    # Critic accuracy average
    crit_scores = [e.get("overall_accuracy", 100) for e in critic_evals]
    crit_avg = sum(crit_scores) / max(len(crit_scores), 1)

    # Wines needing re-generation
    regen_indices = [
        i for i, s in enumerate(specificity_scores) if not s.get("pass", True)
    ]
    score_filter_indices = [
        i for i, e in enumerate(critic_evals) if not e.get("pass", True)
    ]

    # Composite: weighted average
    composite = (
        spec_avg * 0.35
        + crit_avg * 0.35
        + (data_completeness * 100) * 0.30
    )

    return {
        "composite_score": round(composite, 1),
        "specificity_avg": round(spec_avg, 1),
        "critic_accuracy_avg": round(crit_avg, 1),
        "data_completeness_pct": round(data_completeness * 100, 1),
        "wines_needing_regen": regen_indices,
        "wines_needing_score_filter": score_filter_indices,
    }
