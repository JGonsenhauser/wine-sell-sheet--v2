"""
Producer Profile Agent — generates a fact-checked 2-3 sentence producer paragraph.

Two-stage LLM approach with confidence gating:
  Stage 1: Generate a concise paragraph + confidence level. If confidence is "none",
           stop immediately and return unverified status.
  Stage 2: Fact-check the paragraph; only confident claims survive.

Profiles are cached to assets/logos/{slug}/profile.json. Unverified results are
cached with a timestamp and re-checked after UNVERIFIED_TTL_DAYS.
"""

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta

from openai import OpenAI

from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL

logger = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()

UNVERIFIED_TTL_DAYS = 7  # re-check unverified producers after this many days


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

CRITICAL: You must also assess your confidence in the information:
- "high" — you are certain this producer exists and the details are accurate
- "medium" — you believe this producer exists but are less sure about specific details
- "none" — you have no verified knowledge of this producer; do NOT guess or fabricate

If your confidence is "none", return: {"paragraph": "", "confidence": "none"}
Do NOT invent information about producers you don't recognize.

Return ONLY valid JSON: {"paragraph": "...", "confidence": "high|medium|none"}"""


def _generate_profile(producer_name: str) -> tuple[str, str]:
    """Stage 1: ask the LLM for a 2-3 sentence paragraph about the producer.
    Returns (paragraph, confidence) where confidence is "high", "medium", or "none".
    """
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
    confidence = data.get("confidence", "medium")
    return (str(paragraph).strip() if paragraph else "", str(confidence).lower())


# ── Stage 2: Fact-check ──────────────────────────────────────────────────────

VERIFY_SYSTEM_PROMPT = """\
You are a strict fact-checker for wine industry claims. You will receive a \
producer name and a paragraph describing that producer.

Assess whether each claim in the paragraph is factually accurate based on your \
knowledge. Remove any fabricated details — wrong founding years, incorrect \
ownership, false awards, wrong country or region, or unverifiable claims. \
Rewrite the paragraph keeping only the claims you are confident are correct. \
Maintain flowing prose (no bullet points or lists).

CRITICAL: If you cannot independently confirm the country, region, or basic \
identity of this producer, return an empty paragraph with confidence "none". \
It is far better to return nothing than to pass along incorrect information.

Return ONLY valid JSON: {"verified_paragraph": "...", "confidence": "high|medium|none"}
If nothing is reliable, return {"verified_paragraph": "", "confidence": "none"}."""


def _verify_profile(producer_name: str, paragraph: str) -> tuple[str, str]:
    """Stage 2: fact-check the generated paragraph, keeping only confident claims.
    Returns (verified_paragraph, confidence).
    """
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
    confidence = data.get("confidence", "medium")
    return (str(verified).strip() if verified else "", str(confidence).lower())


# ── Public API ────────────────────────────────────────────────────────────────

def generate_producer_profile(producer_name: str) -> dict:
    """
    Return a producer profile dict: {"paragraph": "...", "status": "verified"|"unverified"}.

    Checks local cache first (respects TTL for unverified entries). On miss, runs
    two-stage LLM generation + verification and caches the result.

    Returns {"paragraph": "", "status": "unverified"} when no reliable info exists.
    Never raises.
    """
    empty = {"paragraph": "", "status": "unverified"}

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
                cached = {"paragraph": " ".join(cached["bullets"]), "status": "verified"}
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cached, f, indent=2)
                logger.info("Migrated cached profile for '%s' from bullets to paragraph", producer_name)

            # Ensure status field exists (backcompat for old cache entries)
            if "status" not in cached:
                cached["status"] = "verified" if cached.get("paragraph") else "unverified"

            # Check TTL for unverified entries — re-check after UNVERIFIED_TTL_DAYS
            if cached.get("status") == "unverified" and cached.get("cached_at"):
                cached_at = datetime.fromisoformat(cached["cached_at"])
                if datetime.now() - cached_at > timedelta(days=UNVERIFIED_TTL_DAYS):
                    logger.info("Unverified cache expired for '%s', re-generating", producer_name)
                else:
                    logger.info("Using cached unverified profile for '%s' (TTL not expired)", producer_name)
                    return cached
            elif cached.get("status") == "verified":
                logger.info("Using cached verified profile for '%s'", producer_name)
                return cached
            elif cached.get("status") == "unverified":
                # No cached_at field — old unverified entry, re-generate
                logger.info("Unverified cache missing timestamp for '%s', re-generating", producer_name)
            else:
                logger.info("Using cached producer profile for '%s'", producer_name)
                return cached
        except Exception as exc:
            logger.warning("Failed to read cached profile for '%s': %s", producer_name, exc)

    # ── Cache miss: generate + verify ──
    try:
        logger.info("Generating producer profile for '%s'", producer_name)
        raw_paragraph, gen_confidence = _generate_profile(producer_name)

        # Confidence gate: if the LLM has no knowledge, stop immediately
        if gen_confidence == "none" or not raw_paragraph:
            logger.info("Stage 1 returned confidence='%s' for '%s' — marking unverified",
                        gen_confidence, producer_name)
            result = {
                "paragraph": "",
                "status": "unverified",
                "cached_at": datetime.now().isoformat(),
            }
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(result, f, indent=2)
            return result

        verified_paragraph, verify_confidence = _verify_profile(producer_name, raw_paragraph)

        # If verification strips everything or returns no confidence, mark unverified
        if not verified_paragraph or verify_confidence == "none":
            logger.info("Stage 2 returned confidence='%s' for '%s' — marking unverified",
                        verify_confidence, producer_name)
            result = {
                "paragraph": "",
                "status": "unverified",
                "cached_at": datetime.now().isoformat(),
            }
        else:
            result = {
                "paragraph": verified_paragraph,
                "status": "verified",
                "cached_at": datetime.now().isoformat(),
            }

        # Persist to cache
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
        logger.info("Cached producer profile for '%s' (status=%s, %d chars)",
                     producer_name, result["status"], len(result.get("paragraph", "")))

        return result

    except Exception as exc:
        logger.warning("Producer profile generation failed for '%s': %s", producer_name, exc)
        return empty
