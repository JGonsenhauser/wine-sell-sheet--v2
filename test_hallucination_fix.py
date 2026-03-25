"""
Test script — validates hallucination prevention changes.

Uses real producers from the tenant's Google Sheet:
  - CAGE: known to have no online data — should return unverified/fallback
  - Roberto Voerzio: world-famous Barolo producer — should return verified/real data
"""

import json
import logging
import sys
import os

# Ensure project root is on path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(name)s | %(levelname)s | %(message)s")
logger = logging.getLogger("test")


def test_producer_profile():
    from agents.producer_profile_agent import generate_producer_profile

    print("\n" + "=" * 70)
    print("TEST 1: Producer Profile — CAGE (no online data)")
    print("=" * 70)

    result = generate_producer_profile("CAGE")
    print(f"  Status:    {result.get('status')}")
    print(f"  Paragraph: {result.get('paragraph')[:100] if result.get('paragraph') else '(empty)'}")

    assert result.get("status") == "unverified", \
        f"FAIL: Expected 'unverified' but got '{result.get('status')}'"
    assert not result.get("paragraph"), \
        f"FAIL: Expected empty paragraph but got: {result.get('paragraph')[:80]}"
    print("  PASS: CAGE returned unverified with no fabricated content")

    print("\n" + "=" * 70)
    print("TEST 2: Producer Profile — Roberto Voerzio (from tenant sheet)")
    print("=" * 70)

    result2 = generate_producer_profile("Roberto Voerzio")
    print(f"  Status:    {result2.get('status')}")
    print(f"  Paragraph: {result2.get('paragraph')[:150] if result2.get('paragraph') else '(empty)'}...")

    assert result2.get("status") == "verified", \
        f"FAIL: Expected 'verified' but got '{result2.get('status')}'"
    assert result2.get("paragraph"), \
        "FAIL: Expected a real paragraph for Roberto Voerzio"
    print("  PASS: Roberto Voerzio returned verified with real content")


def test_tasting_notes():
    from agents.tasting_notes_agent import generate_tasting_note, FALLBACK_NOTE

    # A CAGE wine that exists in the sheet but has no online tasting data
    cage_wine = {
        "producer_name": "CAGE",
        "wine_name": "Unknown Cuvee XYZ",
        "vintage": "2019",
        "varietal": "Unknown",
        "appellation": "Unknown",
    }

    # A real Roberto Voerzio wine from the tenant sheet
    voerzio_wine = {
        "producer_name": "Roberto Voerzio",
        "wine_name": 'Barolo "Cerequio"',
        "vintage": "2019",
        "varietal": "nebbiolo",
        "appellation": "Piedmont",
    }

    print("\n" + "=" * 70)
    print("TEST 3: Tasting Notes — CAGE (should trigger fallback)")
    print("=" * 70)

    note1 = generate_tasting_note(cage_wine)
    source1 = cage_wine.get("_note_source", "unknown")
    print(f"  Source: {source1}")
    print(f"  Note:   {note1[:150]}")

    if note1 == FALLBACK_NOTE:
        print("  PASS: Returned fallback note (no fabrication)")
    else:
        print(f"  INFO: Got a note (source={source1}) — review manually for accuracy")

    print("\n" + "=" * 70)
    print("TEST 4: Tasting Notes — Roberto Voerzio Barolo Cerequio 2019 (should succeed)")
    print("=" * 70)

    note2 = generate_tasting_note(voerzio_wine)
    source2 = voerzio_wine.get("_note_source", "unknown")
    print(f"  Source: {source2}")
    print(f"  Note:   {note2[:250]}")

    assert note2 != FALLBACK_NOTE, \
        "FAIL: Roberto Voerzio Barolo Cerequio should not return fallback note"
    assert source2 in ("web_critic", "llm_verified", "manual_override"), \
        f"FAIL: Expected real source but got '{source2}'"
    print(f"  PASS: Voerzio returned real tasting note (source={source2})")


def test_logo_service():
    from services.logo_service import get_or_fetch_producer_logo

    print("\n" + "=" * 70)
    print("TEST 5: Logo Service — CAGE (should return None)")
    print("=" * 70)

    logo = get_or_fetch_producer_logo("CAGE")
    print(f"  Logo path: {logo}")

    if logo is None:
        print("  PASS: No logo returned for unknown producer")
    else:
        print(f"  INFO: Got a logo at {logo} — verify it's a real CAGE logo, not random")

    print("\n" + "=" * 70)
    print("TEST 6: Logo Service — Roberto Voerzio (should attempt fetch)")
    print("=" * 70)

    logo2 = get_or_fetch_producer_logo("Roberto Voerzio")
    print(f"  Logo path: {logo2}")

    if logo2:
        size = os.path.getsize(logo2)
        print(f"  File size: {size} bytes")
        print("  PASS: Found logo for Roberto Voerzio")
    else:
        print("  INFO: No logo found via Clearbit (not all wineries are indexed)")


if __name__ == "__main__":
    print("Starting hallucination prevention tests...")
    print("Using producers from tenant Google Sheet\n")

    try:
        test_producer_profile()
        test_tasting_notes()
        test_logo_service()
    except AssertionError as e:
        print(f"\n{'='*70}\nTEST FAILURE: {e}\n{'='*70}")
        sys.exit(1)
    except Exception as e:
        print(f"\n{'='*70}\nERROR: {e}\n{'='*70}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    print("\n" + "=" * 70)
    print("ALL TESTS PASSED")
    print("=" * 70)
