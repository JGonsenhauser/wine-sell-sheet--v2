"""
Logo service — fetches producer logos via Clearbit Logo API.

Producer logos are cached persistently to assets/logos/{producer_slug}/logo.png
so they are reused on future requests without another API call.
If no domain is known for a producer, the LLM is asked to guess it.
"""

import json
import logging
import os
import re

import requests
from openai import OpenAI

from config.settings import XAI_API_KEY, XAI_BASE_URL, XAI_MODEL

logger = logging.getLogger(__name__)

CLEARBIT_URL = "https://logo.clearbit.com/{domain}"
REQUEST_TIMEOUT = 5  # seconds


# ── Helpers ───────────────────────────────────────────────────────────────────

def _slug(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "_", s)
    return s[:40]


def _producer_cache_path(producer_name: str) -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    return os.path.join(root, "assets", "logos", _slug(producer_name), "logo.png")


def _guess_domains_via_llm(producer_name: str) -> list[str]:
    """Ask the LLM for up to 3 likely official website domains for a wine producer."""
    try:
        client = OpenAI(api_key=XAI_API_KEY, base_url=XAI_BASE_URL)
        response = client.chat.completions.create(
            model=XAI_MODEL,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a wine industry expert. Given a wine producer name, "
                        "return up to 3 most likely official website domains, ordered "
                        "from most to least likely (e.g. 'caymusvineyards.com'). "
                        "Return ONLY valid JSON: {\"domains\": [\"domain1.com\", \"domain2.com\"]} "
                        "CRITICAL: If you are not confident this producer has an official "
                        "website, return {\"domains\": []}. Do NOT guess generic or "
                        "unrelated domains. Only return domains you are highly confident "
                        "belong to this specific wine producer."
                    ),
                },
                {"role": "user", "content": producer_name},
            ],
            temperature=0.0,
        )
        data = json.loads(response.choices[0].message.content)
        raw = data.get("domains", [])
        if isinstance(raw, list):
            domains = [d.strip().lower() for d in raw if isinstance(d, str) and "." in d]
            if domains:
                logger.info("LLM guessed domains for '%s': %s", producer_name, domains)
                return domains
    except Exception as exc:
        logger.warning("LLM domain lookup failed for '%s': %s", producer_name, exc)
    return []


# ── Public API ────────────────────────────────────────────────────────────────

def get_or_fetch_producer_logo(producer_name: str, producer_domain: str | None = None) -> str | None:
    """
    Return a persistent local path to the producer's logo.

    Priority:
      1. Local cache: assets/logos/{slug}/logo.png
      2. Clearbit fetch using producer_domain (from sheet)
      3. Clearbit fetch using LLM-guessed domain (when no domain in sheet)

    Fetched logos are saved to the cache for future reuse.
    Returns None if the logo cannot be obtained.
    """
    cache_path = _producer_cache_path(producer_name)
    if os.path.exists(cache_path):
        logger.info("Using cached producer logo for '%s'", producer_name)
        return cache_path

    # Build candidate domain list: sheet domain first, then LLM guesses
    candidates = []
    sheet_domain = (producer_domain or "").strip().lower()
    if sheet_domain:
        candidates.append(sheet_domain)
    candidates.extend(_guess_domains_via_llm(producer_name))

    if not candidates:
        logger.warning("No domain candidates for producer '%s' — skipping logo", producer_name)
        return None

    # Try each candidate against Clearbit until one succeeds
    for domain in candidates:
        url = CLEARBIT_URL.format(domain=domain)
        try:
            response = requests.get(url, timeout=REQUEST_TIMEOUT)
            if response.status_code == 200 and "image" in response.headers.get("Content-Type", ""):
                content = response.content
                # Quality check: reject tiny images (tracking pixels, broken favicons)
                if len(content) < 500:
                    logger.debug(
                        "Rejecting logo for '%s' via '%s': too small (%d bytes, likely tracking pixel)",
                        producer_name, domain, len(content),
                    )
                    continue
                # Quality check: verify minimum dimensions if PIL is available
                if not _check_min_dimensions(content, min_size=50):
                    logger.debug(
                        "Rejecting logo for '%s' via '%s': below minimum dimensions",
                        producer_name, domain,
                    )
                    continue
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                with open(cache_path, "wb") as f:
                    f.write(content)
                logger.info("Cached producer logo for '%s' via domain '%s'", producer_name, domain)
                return cache_path
            else:
                logger.debug(
                    "Clearbit logo not found for domain '%s' (status %d)",
                    domain, response.status_code,
                )
        except requests.RequestException as exc:
            logger.debug("Clearbit fetch failed for domain '%s': %s", domain, exc)

    logger.warning("All domain candidates failed for producer '%s'", producer_name)
    return None


def _check_min_dimensions(image_bytes: bytes, min_size: int = 50) -> bool:
    """
    Check that an image is at least min_size x min_size pixels.
    Returns True if dimensions are acceptable or if PIL is not available
    (fail open — don't reject logos just because PIL isn't installed).
    """
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(image_bytes))
        w, h = img.size
        if w < min_size or h < min_size:
            return False
        return True
    except ImportError:
        return True  # PIL not available — accept the image
    except Exception:
        return True  # can't parse — accept rather than reject


def get_distributor_logo_path(logo_filename: str) -> str:
    """
    Return the absolute path to a tenant's distributor logo.
    logo_filename is the path from tenants.json, relative to the project root
    (e.g. "assets/logos/pacific_crest/logo.png").

    Raises FileNotFoundError if the logo is missing.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)  # sell_sheet_agent/
    logo_path = os.path.join(root, logo_filename)

    if not os.path.exists(logo_path):
        raise FileNotFoundError(
            f"Distributor logo not found at: {logo_path}\n"
            f"Add the logo file at: {logo_filename}"
        )
    return logo_path


def cleanup_temp_logo(path: str | None) -> None:
    """Remove a temporary logo file if it exists."""
    if path and os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass
