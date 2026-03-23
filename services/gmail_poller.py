"""
Gmail IMAP poller — background thread that checks the agent's Gmail inbox
for new (UNSEEN) emails every GMAIL_POLL_INTERVAL seconds.

Each new email is parsed and handed to orchestrator.run() which runs the
full pipeline and sends the sell sheet reply.

Started once at app boot via start_poller(). Designed to run in a single
gunicorn worker (--workers 1) to avoid duplicate processing.
"""

import email
import imaplib
import logging
import re
import threading
import time
from email.header import decode_header

import orchestrator
from config.settings import GMAIL_ADDRESS, GMAIL_APP_PASSWORD, GMAIL_POLL_INTERVAL

logger = logging.getLogger(__name__)

IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993  # SSL


def start_poller() -> None:
    """
    Start the Gmail IMAP poller in a daemon background thread.
    Call this once at app startup. The thread will run until the process exits.
    """
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        logger.error(
            "Gmail poller NOT started — GMAIL_ADDRESS or GMAIL_APP_PASSWORD is not set. "
            "Set these in your .env file."
        )
        return

    logger.info(
        "Starting Gmail poller for %s (interval=%ds)", GMAIL_ADDRESS, GMAIL_POLL_INTERVAL
    )
    t = threading.Thread(target=_poll_loop, daemon=True, name="gmail-poller")
    t.start()


def _poll_loop() -> None:
    """Main poller loop. Runs forever until the process exits."""
    while True:
        try:
            _check_inbox()
        except imaplib.IMAP4.error as exc:
            logger.error("IMAP error (will retry): %s", exc)
        except Exception:
            logger.exception("Unexpected poller error (will retry)")
        time.sleep(GMAIL_POLL_INTERVAL)


def _check_inbox() -> None:
    """
    Connect to Gmail IMAP, fetch all UNSEEN messages, process each one,
    then mark them as Seen.
    """
    with imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT) as imap:
        imap.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        imap.select("INBOX")

        _, data = imap.search(None, "UNSEEN")
        msg_ids = data[0].split()

        if not msg_ids:
            return

        logger.info("Found %d unseen email(s) to process", len(msg_ids))

        for uid in msg_ids:
            try:
                _, raw_data = imap.fetch(uid, "(RFC822)")
                raw_bytes = raw_data[0][1]
                msg = email.message_from_bytes(raw_bytes)

                sender, subject, body = _parse_message(msg)

                if not sender:
                    logger.warning("Skipping email with no sender (uid=%s)", uid)
                    imap.store(uid, "+FLAGS", "\\Seen")
                    continue

                logger.info("Processing email from=%s subject=%s", sender, subject)
                orchestrator.run(sender, subject, body, raw_msg=msg)

            except Exception:
                logger.exception("Failed to process email uid=%s", uid)
            finally:
                # Always mark as seen so we don't retry failed emails forever
                imap.store(uid, "+FLAGS", "\\Seen")


def _parse_message(msg: email.message.Message) -> tuple[str, str, str]:
    """
    Extract sender email address, subject, and plain-text body from a parsed email.

    Returns (sender, subject, body). Any field may be empty string on failure.
    """
    # ── Sender ───────────────────────────────────────────────────────────────
    from_raw = msg.get("From", "")
    sender = _extract_email_address(from_raw)

    # ── Subject ───────────────────────────────────────────────────────────────
    subject_raw = msg.get("Subject", "")
    subject = _decode_header_value(subject_raw)

    # ── Body ─────────────────────────────────────────────────────────────────
    body = ""
    if msg.is_multipart():
        # Walk parts: prefer text/plain, fall back to text/html
        plain_parts = []
        html_parts = []
        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition", ""))
            if "attachment" in disposition:
                continue
            charset = part.get_content_charset() or "utf-8"
            if content_type == "text/plain":
                try:
                    plain_parts.append(part.get_payload(decode=True).decode(charset, errors="replace"))
                except Exception:
                    pass
            elif content_type == "text/html":
                try:
                    html_parts.append(part.get_payload(decode=True).decode(charset, errors="replace"))
                except Exception:
                    pass
        if plain_parts:
            body = "\n".join(plain_parts)
        elif html_parts:
            body = _strip_html("\n".join(html_parts))
    else:
        charset = msg.get_content_charset() or "utf-8"
        try:
            raw = msg.get_payload(decode=True).decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                body = _strip_html(raw)
            else:
                body = raw
        except Exception:
            body = ""

    # Strip quoted reply chains (lines starting with ">")
    body = _strip_quoted_reply(body)

    return sender, subject, body.strip()


def _extract_email_address(from_field: str) -> str:
    """Extract bare email address from a From header like 'Name <email@example.com>'."""
    match = re.search(r"<([^>]+)>", from_field)
    if match:
        return match.group(1).strip()
    # If no angle brackets, the whole field may just be the address
    addr = from_field.strip().strip('"').strip("'")
    return addr if "@" in addr else ""


def _decode_header_value(value: str) -> str:
    """Decode encoded email header values (e.g. UTF-8 encoded subjects)."""
    try:
        parts = decode_header(value)
        decoded = []
        for part, charset in parts:
            if isinstance(part, bytes):
                decoded.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                decoded.append(part)
        return "".join(decoded)
    except Exception:
        return value


def _strip_html(html: str) -> str:
    """Remove HTML tags and collapse whitespace."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _strip_quoted_reply(body: str) -> str:
    """Remove quoted reply lines (lines beginning with >) from email body."""
    lines = body.splitlines()
    clean = [line for line in lines if not line.strip().startswith(">")]
    return "\n".join(clean).strip()
