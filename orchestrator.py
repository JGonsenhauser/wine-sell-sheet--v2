"""
Orchestrator v2 — the main pipeline that sequences all steps to process
an inbound email and produce a sell sheet.

v2 additions:
  - Outlet research: detect outlet name → research → build profile
  - Fit analysis: score each wine's fit against the outlet
  - Context-aware tasting notes: adapt tone/pairings to outlet type
  - Quality evaluation loop: autoresearch-style generate → evaluate → re-gen
  - Critic score verification: strip unverified scores before rendering
  - Portfolio ingestion: admin subject-line trigger for pricebook updates
  - New sheet types: btg_proposal, seasonal, competitive, portfolio_overview

Flow (v2):
  0. Check if this is a portfolio update (subject line trigger) → branch
  1. Resolve sender email → tenant + rep
  2. Parse email body → wine list + sheet_type + outlet_name
  3. Research outlet (if outlet_name detected)
  4. Look up wines in tenant's Google Sheet (fuzzy match)
  5. Fit analysis: score wines against outlet profile + reorder
  6. Enrich: tasting notes (with outlet context) + critic scores (parallel)
  7. Quality evaluation: verify critic scores, check note specificity
  8. Build .docx sell sheet with tenant branding
  9. Email .docx back to sender
"""

import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

from agents.critic_scores_agent import get_critic_scores
from agents.fit_analysis_agent import analyze_fit
from agents.outlet_research_agent import research_outlet, get_outlet_description
from agents.parser_agent import parse_wine_request
from agents.producer_profile_agent import generate_producer_profile
from agents.quality_evaluator import (
    evaluate_critic_scores,
    filter_verified_scores,
)
from agents.tasting_notes_agent import generate_tasting_note, FALLBACK_NOTE
from services.db_service import log_request
from services.docx_service import build_sell_sheet
from services.email_service import send_ack_reply, send_error_reply, send_sell_sheet
from services.logo_service import get_or_fetch_producer_logo
from services.portfolio_ingestion_service import is_portfolio_update, extract_tenant_id
from services.sheets_service import (
    lookup_wines,
    get_cached_producer,
    save_producer,
    get_cached_tasting_note,
    save_tasting_note,
)
from services.tenant_service import UnregisteredSenderError, resolve_tenant

logger = logging.getLogger(__name__)

MAX_LLM_WORKERS = 8

_HELP_KEYWORDS = {"help", "templates", "template", "how to", "instructions", "examples"}

HELP_REPLY_TEXT = """\
Hi! Here's how to request sell sheets from the agent.


━━━ SINGLE PRODUCER SELL SHEET ━━━
(All wines from one producer — detected automatically)

  Make a sell sheet for:
  Caymus Special Selection Cabernet Sauvignon 2021
  Caymus Napa Valley Cabernet Sauvignon 2022
  Caymus Grand Durif Petite Sirah 2021


━━━ MULTI-PRODUCER SELL SHEET ━━━
(Wines from 2+ producers — detected automatically)

  Make a sell sheet for:
  Caymus Special Selection Cabernet Sauvignon 2021
  Jordan Cabernet Sauvignon 2020
  Silver Oak Alexander Valley Cabernet Sauvignon 2019


━━━ WINE EVENT ORDER SHEET ━━━
(Include an event keyword: "event order sheet", "wine event", "tasting event", "pour list")

  Make an event order sheet for:
  Caymus Cabernet Sauvignon 2021
  Jordan Cabernet Sauvignon 2020
  Stag's Leap Artemis Cabernet 2021
  Silver Oak Napa Valley 2019


━━━ BY-THE-GLASS PROPOSAL ━━━
(Include "by the glass" or "BTG" in your message)

  Make a BTG proposal for The Wine Room:
  Caymus Chardonnay 2022
  Rodaro Sauvignon Blanc 2023
  Stag's Leap Artemis Cabernet 2021


━━━ TARGETED SELL SHEET ━━━
(Include an account/outlet name — the agent researches it automatically)

  Make a sell sheet for The Capital Grille:
  Caymus Special Selection 2021
  Jordan Cabernet 2020
  Silver Oak Alexander Valley 2019


━━━ TIPS ━━━
• Producer name is required for every wine
• Vintage and varietal are optional but improve matching
• Shorthand works: "Rodaro Sauvignon" → Producer=Rodaro, Wine=Sauvignon
• Include an account name and the agent tailors notes to that outlet
• If a wine isn't found, you'll get a note listing what was missed

Just reply with your wines and the agent will do the rest!
"""


def _is_help_request(email_body: str) -> bool:
    stripped = email_body.strip().lower()
    if len(stripped) > 80:
        return False
    return any(kw in stripped for kw in _HELP_KEYWORDS)


def run(sender_email: str, subject: str, email_body: str, raw_msg=None) -> None:
    """
    Full pipeline.  Logs all errors and sends an error reply to the user
    rather than letting exceptions propagate to Flask.

    Args:
        sender_email: bare email address
        subject: email subject line
        email_body: plain-text email body
        raw_msg: original email.message.Message (for portfolio attachment extraction)
    """
    start_ms = int(time.time() * 1000)

    # ── Check for portfolio update (admin-only, subject-line trigger) ──
    if is_portfolio_update(subject):
        _handle_portfolio_update(sender_email, subject, email_body, raw_msg, start_ms)
        return

    try:
        _run_pipeline(sender_email, subject, email_body)
    except UnregisteredSenderError:
        logger.warning("Unregistered sender: %s", sender_email)
        log_request(
            sender_email=sender_email,
            status="unregistered",
            error_message="Email not registered in any tenant",
            processing_ms=int(time.time() * 1000) - start_ms,
        )
        send_error_reply(
            sender_email,
            subject,
            "Hi,\n\nYour email address is not registered in our sell sheet system.\n\n"
            "Please contact your administrator to be added.\n\nThank you!",
        )
    except EmptyEmailError:
        log_request(
            sender_email=sender_email,
            status="empty_request",
            error_message="No wines identified in email body",
            processing_ms=int(time.time() * 1000) - start_ms,
        )
        send_error_reply(
            sender_email,
            subject,
            "Hi,\n\nI couldn't find any wines or producers in your message. "
            "Please resend with the wines you'd like, and specify which type of sheet you need.\n\n"
            "Examples:\n"
            '  Sell sheet:   "Make a sell sheet for Caymus Special Selection 2021 and Jordan Cab 2020"\n'
            '  Event sheet:  "Make an event sheet for Caymus, Stag\'s Leap, and Silver Oak"\n'
            '  Targeted:     "Make a sell sheet for The Capital Grille: Caymus Cab 2021, Jordan Cab 2020"\n\n'
            "Thanks!",
        )
    except Exception as exc:
        logger.exception("Unhandled error in pipeline for %s", sender_email)
        log_request(
            sender_email=sender_email,
            status="error",
            error_message=str(exc),
            processing_ms=int(time.time() * 1000) - start_ms,
        )
        send_error_reply(
            sender_email,
            subject,
            f"Hi,\n\nSomething went wrong while generating your sell sheet.\n\n"
            f"Error: {exc}\n\n"
            "Please try again or contact your administrator.",
        )


def _run_pipeline(sender_email: str, subject: str, email_body: str) -> None:
    pipeline_start = int(time.time() * 1000)

    # ── Step 0: Resolve tenant ────────────────────────────────────────────────
    logger.info("Step 0: resolving tenant for %s", sender_email)
    tenant, rep = resolve_tenant(sender_email)

    # ── Help request shortcut ─────────────────────────────────────────────────
    if _is_help_request(email_body):
        logger.info("Help request from %s — sending templates", sender_email)
        send_error_reply(sender_email, subject, HELP_REPLY_TEXT)
        return

    # ── Acknowledgment email ──────────────────────────────────────────────────
    send_ack_reply(sender_email, subject)

    # ── Step 1: Parse email ───────────────────────────────────────────────────
    logger.info("Step 1: parsing email from %s", sender_email)
    parsed = parse_wine_request(email_body)

    if not parsed["wines"] or parsed["sheet_type"] == "unknown":
        raise EmptyEmailError("No wines found in email body")

    sheet_type = parsed["sheet_type"]
    outlet_name = parsed.get("outlet_name")
    logger.info(
        "sheet_type=%s, wines_requested=%d, outlet=%s",
        sheet_type, len(parsed["wines"]), outlet_name or "none",
    )

    # ── Step 2: Research outlet (if detected) ─────────────────────────────────
    outlet_profile = None
    outlet_context = None
    outlet_type = None

    if outlet_name:
        logger.info("Step 2: researching outlet '%s'", outlet_name)
        outlet_profile = research_outlet(outlet_name)
        outlet_type = outlet_profile.get("outlet_type")
        outlet_context = get_outlet_description(outlet_profile)
        logger.info("Outlet profile: type=%s", outlet_type)
    else:
        logger.info("Step 2: no outlet detected, skipping research")

    # ── Step 3: Lookup wines in tenant's Google Sheet ─────────────────────────
    sheets_id = tenant["google_sheets_id"]
    logger.info("Step 3: looking up wines in sheet %s", sheets_id)
    wines = lookup_wines(parsed["wines"], sheets_id=sheets_id)
    logger.info("Resolved to %d wine record(s)", len(wines))

    not_found = [w for w in wines if w.get("_not_found")]
    found = [w for w in wines if not w.get("_not_found")]

    if not found:
        raise EmptyEmailError("None of the requested wines were found in the sheet")

    if not_found:
        for w in not_found:
            logger.warning("Not found: %s / %s", w.get("producer_name"), w.get("wine_name"))

    # ── Step 4: Fit analysis (if outlet researched) ───────────────────────────
    if outlet_profile and outlet_profile.get("outlet_type") != "unknown":
        logger.info("Step 4: analyzing wine-outlet fit for %d wines", len(found))
        found = analyze_fit(found, outlet_profile)
    else:
        logger.info("Step 4: skipping fit analysis (no outlet context)")

    # ── Step 5: Check sheet cache for producer info ─────────────────────────
    producer_profile = None
    profile_producer = None
    if sheet_type == "single_producer" and found:
        profile_producer = found[0].get("producer_name", "")
        # Check Google Sheet for cached producer info
        cached_prod = get_cached_producer(profile_producer, sheets_id)
        if cached_prod and cached_prod.get("status") == "verified" and cached_prod.get("summary"):
            logger.info("Using sheet-cached producer profile for '%s'", profile_producer)
            producer_profile = {
                "paragraph": cached_prod["summary"],
                "status": "verified",
            }

    # ── Step 5b: Check sheet cache for tasting notes ──────────────────────────
    if sheet_type != "wine_event":
        for wine in found:
            cached_note, cached_source = get_cached_tasting_note(
                wine.get("producer_name", ""),
                wine.get("wine_name", ""),
                str(wine.get("vintage", "")),
                sheets_id,
            )
            if cached_note and not outlet_type:
                # Only use cached notes when no outlet context (outlet-specific notes vary)
                wine["_cached_tasting_note"] = cached_note
                wine["_cached_note_source"] = cached_source
                logger.info("Using sheet-cached tasting note for %s", wine.get("wine_name", "?"))

    # ── Step 6: Enrich with tasting notes + critic scores (parallel) ──────────
    if sheet_type == "wine_event":
        logger.info("Step 6: skipping enrichment for wine_event sheet")
        enriched = found
    else:
        logger.info("Step 6: enriching %d wines with LLM tasting notes and critic scores", len(found))
        enriched, enriched_profile = _enrich_wines_parallel(
            found,
            profile_producer=profile_producer if not producer_profile else None,
            outlet_context=outlet_context,
            outlet_type=outlet_type,
        )
        if enriched_profile and not producer_profile:
            producer_profile = enriched_profile

    # ── Step 7: Quality evaluation — verify critic scores ─────────────────────
    if sheet_type != "wine_event":
        logger.info("Step 7: verifying critic scores")
        for wine in enriched:
            scores = wine.get("critic_scores", [])
            if scores:
                eval_result = evaluate_critic_scores(scores, wine)
                if not eval_result.get("pass", True):
                    verified = filter_verified_scores(eval_result)
                    removed_count = len(scores) - len(verified)
                    if removed_count > 0:
                        logger.info(
                            "Removed %d unverified score(s) for %s",
                            removed_count, wine.get("wine_name", "?"),
                        )
                    wine["critic_scores"] = verified

    # ── Step 7b: Write back to Google Sheet ───────────────────────────────────
    if sheet_type != "wine_event":
        _write_back_to_sheet(enriched, producer_profile, profile_producer, sheets_id)

    # ── Step 8: Build data-notes for email ────────────────────────────────────
    data_notes = _build_data_notes(enriched, producer_profile, profile_producer)

    # ── Step 9: Build .docx with tenant branding ──────────────────────────────
    logger.info("Step 9: building %s sell sheet for tenant '%s'", sheet_type, tenant["id"])
    docx_buffer = build_sell_sheet(
        enriched, sheet_type, tenant=tenant, rep=rep,
        producer_profile=producer_profile,
        outlet_profile=outlet_profile,
    )

    # ── Step 10: Send email ───────────────────────────────────────────────────
    filename = _make_filename(enriched, sheet_type, outlet_name)
    if sheet_type == "wine_event":
        reply_subject = f"Re: {subject} — Your Event Order Sheet" if subject else "Your Event Order Sheet is Ready"
    elif outlet_name:
        reply_subject = f"Re: {subject} — Sell Sheet for {outlet_name}" if subject else f"Sell Sheet for {outlet_name}"
    else:
        reply_subject = f"Re: {subject} — Your Sell Sheet" if subject else "Your Sell Sheet is Ready"

    logger.info("Step 10: sending sell sheet to %s (%s)", sender_email, filename)
    send_sell_sheet(
        sender_email, reply_subject, docx_buffer, filename,
        not_found_wines=not_found, data_notes=data_notes or None,
    )

    processing_ms = int(time.time() * 1000) - pipeline_start
    logger.info("Pipeline complete for %s (%dms)", sender_email, processing_ms)

    log_request(
        sender_email=sender_email,
        tenant_id=tenant.get("id", ""),
        rep_name=rep.get("name", ""),
        sheet_type=sheet_type,
        wines_requested=json.dumps(parsed.get("wines", [])),
        wines_found_count=len(found),
        wines_not_found=json.dumps([
            {"producer": w.get("producer_name", ""), "wine_name": w.get("wine_name", "")}
            for w in not_found
        ]),
        status="success",
        processing_ms=processing_ms,
    )


def _enrich_wines_parallel(
    wines: list[dict],
    profile_producer: str | None = None,
    outlet_context: str | None = None,
    outlet_type: str | None = None,
) -> tuple[list[dict], dict | None]:
    """
    Add 'tasting_note' and 'critic_scores' to each wine dict.
    Tasting notes are now context-aware (adapted to outlet).
    Uses cached tasting notes from the sheet when available (no outlet context).
    """
    enriched = [dict(w) for w in wines]
    producer_profile = None

    tasks = {}
    with ThreadPoolExecutor(max_workers=MAX_LLM_WORKERS) as executor:
        for i, wine in enumerate(enriched):
            # Use cached tasting note if available (set by orchestrator from sheet cache)
            cached_note = wine.pop("_cached_tasting_note", None)
            cached_source = wine.pop("_cached_note_source", None)
            if cached_note:
                enriched[i]["tasting_note"] = cached_note
                enriched[i]["_note_source"] = cached_source or "sheet_cache"
            else:
                tasks[executor.submit(
                    generate_tasting_note, wine,
                    outlet_context=outlet_context,
                    outlet_type=outlet_type,
                )] = ("note", i)

            tasks[executor.submit(get_critic_scores, wine)] = ("scores", i)

        if profile_producer:
            tasks[executor.submit(generate_producer_profile, profile_producer)] = ("profile", -1)

        for future in as_completed(tasks):
            task_type, idx = tasks[future]
            try:
                result = future.result()
                if task_type == "note":
                    enriched[idx]["tasting_note"] = result
                elif task_type == "scores":
                    enriched[idx]["critic_scores"] = result
                elif task_type == "profile":
                    producer_profile = result
            except Exception as exc:
                logger.warning("Enrichment failed (type=%s, idx=%d): %s", task_type, idx, exc)
                if task_type == "note":
                    enriched[idx]["tasting_note"] = ""
                elif task_type == "scores":
                    enriched[idx]["critic_scores"] = []

    return enriched, producer_profile


def _write_back_to_sheet(
    wines: list[dict],
    producer_profile: dict | None,
    profile_producer: str | None,
    sheets_id: str,
) -> None:
    """Write verified producer info and tasting notes back to Google Sheet for caching."""
    try:
        # Write producer info
        if profile_producer and producer_profile:
            logo_path = get_or_fetch_producer_logo(profile_producer)
            save_producer(
                producer_name=profile_producer,
                summary=producer_profile.get("paragraph", ""),
                country="",  # extracted from profile if available
                region="",
                logo_cached=logo_path is not None,
                status=producer_profile.get("status", "unverified"),
                sheets_id=sheets_id,
            )

        # Write tasting notes (only non-fallback, non-outlet-specific notes)
        for wine in wines:
            note = wine.get("tasting_note", "")
            source = wine.get("_note_source", "")
            if note and note != FALLBACK_NOTE and source in ("web_critic", "llm_verified"):
                save_tasting_note(
                    producer_name=wine.get("producer_name", ""),
                    wine_name=wine.get("wine_name", ""),
                    vintage=str(wine.get("vintage", "")),
                    note=note,
                    source=source,
                    sheets_id=sheets_id,
                )
    except Exception as exc:
        logger.warning("Failed to write back to sheet: %s", exc)


def _build_data_notes(
    wines: list[dict],
    producer_profile: dict | None,
    profile_producer: str | None,
) -> list[str]:
    """Build a list of human-readable data-gap notes for the email body."""
    notes = []

    # Check producer profile status
    if producer_profile and producer_profile.get("status") == "unverified":
        notes.append("No confirmed producer information was available"
                     + (f" for {profile_producer}." if profile_producer else "."))

    # Check for missing logo (single producer sheets)
    if profile_producer:
        logo_path = get_or_fetch_producer_logo(profile_producer)
        if not logo_path:
            notes.append(
                f"No logo image could be found for {profile_producer} — "
                "the producer name has been typed on the sell sheet instead."
            )

    # Check for fallback tasting notes
    fallback_wines = [
        w.get("wine_name", "Unknown")
        for w in wines
        if w.get("tasting_note") == FALLBACK_NOTE
    ]
    if fallback_wines:
        if len(fallback_wines) <= 3:
            wine_list = ", ".join(fallback_wines)
            notes.append(f"No verified tasting notes were available for: {wine_list}.")
        else:
            notes.append(
                f"No verified tasting notes were available for {len(fallback_wines)} wines on this sheet."
            )

    return notes


def _handle_portfolio_update(
    sender_email: str, subject: str, email_body: str, raw_msg, start_ms: int,
) -> None:
    """Handle a portfolio update request (admin-only)."""
    from services.portfolio_ingestion_service import (
        extract_attachment, parse_pricebook, compute_diff, format_diff_summary,
    )
    from services.sheets_service import _fetch_all_wines

    try:
        tenant, rep = resolve_tenant(sender_email)
        target_tenant_id = extract_tenant_id(subject)

        if not target_tenant_id:
            send_error_reply(sender_email, subject,
                "Could not parse tenant ID from subject line.\n"
                "Use format: UPDATE PORTFOLIO: <tenant_id>")
            return

        if tenant["id"] != target_tenant_id:
            send_error_reply(sender_email, subject,
                f"You are registered under tenant '{tenant['id']}' but attempted "
                f"to update '{target_tenant_id}'. You can only update your own tenant.")
            return

        if raw_msg is None:
            send_error_reply(sender_email, subject,
                "No attachment found. Please attach a PDF or Excel pricebook.")
            return

        file_bytes, filename = extract_attachment(raw_msg)
        if file_bytes is None:
            send_error_reply(sender_email, subject,
                "No PDF or Excel attachment found. Please attach your updated pricebook.")
            return

        send_ack_reply(sender_email, subject)
        new_wines = parse_pricebook(file_bytes, filename)

        if not new_wines:
            send_error_reply(sender_email, subject,
                "Could not extract any wines from the attached pricebook. "
                "Please check the file format and try again.")
            return

        current_wines = _fetch_all_wines(tenant["google_sheets_id"])
        diff = compute_diff(new_wines, current_wines)
        summary = format_diff_summary(diff)

        send_error_reply(sender_email,
            f"Re: {subject} — Portfolio Update Preview",
            f"Hi {rep.get('name', '')},\n\n"
            f"I parsed {len(new_wines)} wines from {filename}.\n\n{summary}")

        processing_ms = int(time.time() * 1000) - start_ms
        log_request(
            sender_email=sender_email,
            tenant_id=tenant.get("id", ""),
            rep_name=rep.get("name", ""),
            sheet_type="portfolio_update",
            wines_requested=json.dumps([]),
            wines_found_count=len(new_wines),
            status="pending_confirmation",
            processing_ms=processing_ms,
        )

    except UnregisteredSenderError:
        send_error_reply(sender_email, subject,
            "Your email is not registered. Only registered reps can update portfolios.")
    except Exception as exc:
        logger.exception("Portfolio update failed for %s", sender_email)
        send_error_reply(sender_email, subject,
            f"Portfolio update failed: {exc}\nPlease try again or contact support.")


def _make_filename(wines: list[dict], sheet_type: str, outlet_name: str | None = None) -> str:
    today = date.today().strftime("%Y%m%d")
    if sheet_type == "wine_event":
        slug = "wine_event"
    elif sheet_type == "btg_proposal":
        slug = "btg_proposal"
    elif sheet_type == "single_producer" and wines:
        producer = wines[0].get("producer_name", "producer")
        slug = _slugify(producer)
    elif outlet_name:
        slug = _slugify(outlet_name)
    else:
        slug = "sell_sheet"
    return f"{slug}_{today}.docx"


def _slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "_", text)
    return text[:40]


class EmptyEmailError(Exception):
    pass
