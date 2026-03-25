"""
Email service — sends outbound emails (sell sheets, ack replies, error replies) via Gmail SMTP.
Uses Python stdlib only: smtplib, email.mime — no third-party packages needed.

Inbound email handling is in services/gmail_poller.py.

Retry policy: _send() attempts delivery up to SMTP_MAX_RETRIES times with
exponential backoff (2s, 4s) before raising. This protects against transient
Gmail rate limits or network blips that would otherwise silently lose a reply.
"""

import logging
import smtplib
import time
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import encoders
from io import BytesIO

from config.settings import GMAIL_ADDRESS, GMAIL_APP_PASSWORD

logger = logging.getLogger(__name__)

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465  # SSL

SMTP_MAX_RETRIES   = 3
SMTP_RETRY_DELAY_S = 2   # seconds — doubles on each retry (2s, 4s)


def send_ack_reply(to_email: str, original_subject: str) -> None:
    """
    Send an immediate acknowledgment reply so the rep knows their request
    was received and the agent is working on it.

    Called at the very start of the pipeline, before any LLM processing begins.
    This prevents reps from resending due to perceived silence.
    """
    subject = f"Re: {original_subject}" if original_subject else "Sell Sheet Agent — On It"
    body = (
        "Got your request — building your sell sheet now.\n\n"
        "You'll receive the document in about 30–60 seconds depending on "
        "how many wines were included.\n\n"
        "If you don't hear back within 2 minutes, feel free to resend."
    )
    msg = MIMEMultipart()
    msg["From"]    = GMAIL_ADDRESS
    msg["To"]      = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    try:
        _send(to_email, msg)
        logger.info("Ack reply sent to %s", to_email)
    except Exception as exc:
        # Non-fatal — log and continue. The sell sheet reply is more important.
        logger.warning("Failed to send ack reply to %s: %s", to_email, exc)


def send_sell_sheet(
    to_email: str,
    subject: str,
    docx_buffer: BytesIO,
    filename: str,
    not_found_wines: list[dict] = None,
    data_notes: list[str] = None,
) -> None:
    """
    Send an email with the .docx sell sheet attached via Gmail SMTP.

    Args:
        to_email:        recipient address
        subject:         email subject line
        docx_buffer:     BytesIO containing the .docx file
        filename:        attachment filename (e.g. "sell_sheet_caymus_20240101.docx")
        not_found_wines: list of wine request dicts that had no match in the sheet
        data_notes:      list of human-readable notes about data gaps (missing logo,
                         unverified profile, fallback tasting notes, etc.)
    """
    _check_config()

    msg = MIMEMultipart()
    msg["From"]    = GMAIL_ADDRESS
    msg["To"]      = to_email
    msg["Subject"] = subject

    body_text = "Please find your wine sell sheet attached.\n\n"

    if not_found_wines:
        body_text += "⚠️ The following wines were not found in your wine list and are NOT included on the sheet:\n\n"
        for w in not_found_wines:
            producer  = w.get("producer", w.get("producer_name", "Unknown producer"))
            wine_name = w.get("wine_name") or ""
            vintage   = w.get("vintage") or ""
            line = f"  • {producer}"
            if wine_name:
                line += f" – {wine_name}"
            if vintage:
                line += f" ({vintage})"
            body_text += line + "\n"
        body_text += (
            "\nPlease double-check the spelling or confirm these wines are in your "
            "Google Sheet, then resend your request.\n\n"
        )

    if data_notes:
        body_text += "ℹ️ Data Notes:\n"
        for note in data_notes:
            body_text += f"  • {note}\n"
        body_text += "\n"

    body_text += "Reply to this email if you need any changes."
    msg.attach(MIMEText(body_text, "plain"))

    # Attach the .docx
    part = MIMEBase(
        "application",
        "vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    part.set_payload(docx_buffer.getvalue())
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f'attachment; filename="{filename}"')
    msg.attach(part)

    _send(to_email, msg)
    logger.info("Sell sheet sent to %s (%s)", to_email, filename)


def send_error_reply(to_email: str, original_subject: str, message: str) -> None:
    """Send a plain-text error or clarification reply to the sender."""
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        logger.error("Cannot send error reply — Gmail not configured")
        return

    subject = f"Re: {original_subject}" if original_subject else "Sell Sheet Agent"

    msg = MIMEMultipart()
    msg["From"]    = GMAIL_ADDRESS
    msg["To"]      = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(message, "plain"))

    try:
        _send(to_email, msg)
    except Exception as exc:
        logger.error("Failed to send error reply to %s: %s", to_email, exc)


def _send(to_email: str, msg: MIMEMultipart) -> None:
    """
    Open an SMTP_SSL connection and send the message.

    Retries up to SMTP_MAX_RETRIES times with exponential backoff on failure.
    This protects against transient Gmail rate limits or network errors that
    would otherwise silently drop the reply (the inbound email is already
    marked Seen by the time _send is called, so failures are unrecoverable
    without retry).
    """
    last_exc = None
    for attempt in range(1, SMTP_MAX_RETRIES + 1):
        try:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT) as server:
                server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
                server.sendmail(GMAIL_ADDRESS, to_email, msg.as_string())
            return  # success
        except smtplib.SMTPException as exc:
            last_exc = exc
            if attempt < SMTP_MAX_RETRIES:
                delay = SMTP_RETRY_DELAY_S * (2 ** (attempt - 1))  # 2s, 4s
                logger.warning(
                    "SMTP send failed (attempt %d/%d), retrying in %ds: %s",
                    attempt, SMTP_MAX_RETRIES, delay, exc,
                )
                time.sleep(delay)
            else:
                logger.error(
                    "SMTP send failed after %d attempts for %s: %s",
                    SMTP_MAX_RETRIES, to_email, exc,
                )
    raise last_exc


def _check_config() -> None:
    if not GMAIL_ADDRESS:
        raise RuntimeError("GMAIL_ADDRESS is not configured in .env")
    if not GMAIL_APP_PASSWORD:
        raise RuntimeError("GMAIL_APP_PASSWORD is not configured in .env")
