"""
Producer Profile Agent — generates a fact-checked 2-3 sentence producer paragraph.

Two-stage LLM approach:
  Stage 1: Generate a concise paragraph highlighting what makes the producer notable.
  Stage 2: Fact-check the paragraph; only confident claims survive.

Profiles are cached to assets/logos/{slug}/profile.json and persist indefinitely.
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
    return s[:40]


def _cache_path(producer_name: str) -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    return os.path.join(root, "assets", "logos", _slug(producer_name), "profile.json")


# ── Stage 1: Generate profile ────────────────────────────────────────────────

GENERATE_SYSTEM_PROMPT = """\
You are a wine industry expert. Given a wine producer name, write a concise 2-3 sentence \
paragraph that captures what makes this producer notable.

Weave together the most important aspects — heritage, winemaking philosophy, terroir, \
or recognition — into flowing prose. Do NOT use bullet points or lists.

Be specific and factual — do not fabricate founding years, winemaker names, or awards \
you are not certain about. Only include details you are highly confident are accurate.

Return ONLY valid JSON: {"paragraph": "Your 2-3 sentence paragraph here."}"""


def _generate_profile(producer_name: str) -> str:
    """Stage 1: ask the LLM for a 2-3 sentence paragraph about the producer."""
    client = _get_client()
    response = client.chat.completions.create(
        model=XAI_MODEL,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": GENERATE_SYSTEM_PROMPT},
            {"role": "user", "content": producer_name},
        ],
        temperature=0.3,
    )
    data = json.loads(response.choices[0].message.content)
    paragraph = data.get("paragraph", "")
    return str(paragraph).strip() if paragraph else ""


# ── Stage 2: Fact-check ──────────────────────────────────────────────────────

VERIFY_SYSTEM_PROMPT = """\
You are a strict fact-checker for wine industry claims. You will receive a \
producer name and a paragraph describing that producer.

Assess whether each claim in the paragraph is factually accurate based on your \
knowledge. Remove any fabricated details — wrong founding years, incorrect \
ownership, false awards, or unverifiable claims. Rewrite the paragraph keeping \
only the claims you are confident are correct. Maintain flowing prose (no bullet \
points or lists).

Return ONLY valid JSON: {"verified_paragraph": "..."}
If nothing is reliable, return {"verified_paragraph": ""}."""


def _verify_profile(producer_name: str, paragraph: str) -> str:
    """Stage 2: fact-check the generated paragraph, keeping only confident claims."""
    client = _get_client()
    user_message = (
        f"Producer: {producer_name}\n\n"
        f"Paragraph to verify:\n{paragraph}"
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
    verified = data.get("verified_paragraph", "")
    return str(verified).strip() if verified else ""


# ── Public API ────────────────────────────────────────────────────────────────

def generate_producer_profile(producer_name: str) -> dict:
    """
    Return a producer profile dict: {"paragraph": "..."}.

    Checks local cache first. On miss, runs two-stage LLM generation + verification
    and caches the result for future reuse.

    Returns {"paragraph": ""} on any failure (never raises).
    """
    empty = {"paragraph": ""}

    if not producer_name or not producer_name.strip():
        return empty

    path = _cache_path(producer_name)

    # ── Cache hit ──
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                cached = json.load(f)
            # Migrate old bullet format → paragraph
            if "bullets" in cached and "paragraph" not in cached:
                cached = {"paragraph": " ".join(cached["bullets"])}
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cached, f, indent=2)
                logger.info("Migrated cached profile for '%s' from bullets to paragraph", producer_name)
            logger.info("Using cached producer profile for '%s'", producer_name)
            return cached
        except Exception as exc:
            logger.warning("Failed to read cached profile for '%s': %s", producer_name, exc)

    # ── Cache miss: generate + verify ──
    try:
        logger.info("Generating producer profile for '%s'", producer_name)
        raw_paragraph = _generate_profile(producer_name)

        if not raw_paragraph:
            logger.warning("Stage 1 returned no content for '%s'", producer_name)
            return empty

        verified_paragraph = _verify_profile(producer_name, raw_paragraph)
        result = {"paragraph": verified_paragraph}

        # Persist to cache
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        logger.info("Cached producer profile for '%s' (%d chars)", producer_name, len(verified_paragraph))

        return result

    except Exception as exc:
        logger.warning("Producer profile generation failed for '%s': %s", producer_name, exc)
        return empty
