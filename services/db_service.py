"""
Database service — SQLite-backed request log for the sell sheet agent.

Every pipeline run (success, error, unregistered sender, empty request) writes
one row to the `requests` table. This provides an audit trail, enables the
dashboard, and makes debugging production issues possible.

Schema
------
id              INTEGER  Primary key
timestamp       TEXT     ISO 8601 UTC datetime
sender_email    TEXT     Rep's email address
tenant_id       TEXT     Distributor ID from tenants.json (empty if unregistered)
rep_name        TEXT     Rep's display name (empty if unregistered)
sheet_type      TEXT     single_producer | multi_producer | wine_event | unknown | ''
wines_requested TEXT     JSON array of parsed wine dicts
wines_found_count INTEGER Number of wines matched in the Google Sheet
wines_not_found TEXT     JSON array of {producer, wine_name} dicts for unmatched wines
status          TEXT     success | error | unregistered | empty_request
error_message   TEXT     Exception message (empty on success)
processing_ms   INTEGER  Total pipeline duration in milliseconds

Deployment note
---------------
On Render.com the default filesystem is ephemeral — the DB file resets on each deploy.
For persistent logging across deploys, add a Render Persistent Disk and set the
DB_PATH env var to a path on that disk (e.g. /data/requests.db).
"""

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone

from config.settings import DB_PATH

logger = logging.getLogger(__name__)

# One lock for all writes — SQLite in WAL mode handles concurrent reads fine,
# but serialising writes avoids "database is locked" errors under parallel enrichment.
_write_lock = threading.Lock()

_db_initialised = False
_init_lock = threading.Lock()


# ── Initialisation ────────────────────────────────────────────────────────────

def _ensure_db() -> None:
    """Create the requests table if it doesn't exist. Called lazily on first use."""
    global _db_initialised
    if _db_initialised:
        return
    with _init_lock:
        if _db_initialised:
            return
        try:
            with _connect() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS requests (
                        id                INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp         TEXT    NOT NULL,
                        sender_email      TEXT    NOT NULL DEFAULT '',
                        tenant_id         TEXT    NOT NULL DEFAULT '',
                        rep_name          TEXT    NOT NULL DEFAULT '',
                        sheet_type        TEXT    NOT NULL DEFAULT '',
                        wines_requested   TEXT    NOT NULL DEFAULT '[]',
                        wines_found_count INTEGER NOT NULL DEFAULT 0,
                        wines_not_found   TEXT    NOT NULL DEFAULT '[]',
                        status            TEXT    NOT NULL DEFAULT '',
                        error_message     TEXT    NOT NULL DEFAULT '',
                        processing_ms     INTEGER NOT NULL DEFAULT 0
                    )
                """)
                # Index for the most common dashboard query: recent rows per tenant/rep
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_requests_tenant_ts
                    ON requests (tenant_id, timestamp DESC)
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_requests_sender
                    ON requests (sender_email, timestamp DESC)
                """)
            _db_initialised = True
            logger.info("Request log database ready at: %s", DB_PATH)
        except Exception as exc:
            logger.error("Failed to initialise request log database: %s", exc)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # concurrent read + write
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ── Public API ────────────────────────────────────────────────────────────────

def log_request(
    sender_email: str = "",
    tenant_id: str = "",
    rep_name: str = "",
    sheet_type: str = "",
    wines_requested: str = "[]",
    wines_found_count: int = 0,
    wines_not_found: str = "[]",
    status: str = "",
    error_message: str = "",
    processing_ms: int = 0,
) -> None:
    """
    Write one pipeline run to the requests table.

    All parameters are keyword-only to prevent positional mistakes.
    Missing fields default to empty strings / zero — partial logging is fine
    (e.g. an unregistered sender won't have tenant_id or sheet_type).

    Non-fatal: if the DB write fails, the error is logged but not re-raised
    so a logging failure never breaks the pipeline.
    """
    _ensure_db()
    ts = datetime.now(timezone.utc).isoformat()

    try:
        with _write_lock:
            with _connect() as conn:
                conn.execute(
                    """
                    INSERT INTO requests
                        (timestamp, sender_email, tenant_id, rep_name,
                         sheet_type, wines_requested, wines_found_count,
                         wines_not_found, status, error_message, processing_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        sender_email,
                        tenant_id,
                        rep_name,
                        sheet_type,
                        wines_requested,
                        wines_found_count,
                        wines_not_found,
                        status,
                        error_message,
                        processing_ms,
                    ),
                )
        logger.debug(
            "Logged request: sender=%s status=%s ms=%d",
            sender_email, status, processing_ms,
        )
    except Exception as exc:
        logger.error("Failed to log request to database: %s", exc)


def get_recent_requests(limit: int = 50) -> list[dict]:
    """
    Return the most recent N requests as a list of dicts.
    Used by the dashboard route.
    """
    _ensure_db()
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]
    except Exception as exc:
        logger.error("Failed to fetch recent requests: %s", exc)
        return []


def get_summary_stats() -> dict:
    """
    Return aggregate stats for the dashboard KPI cards.
    Returns a dict with keys: total_all_time, total_this_week, success_rate_pct,
    avg_processing_ms, error_count_this_week.
    """
    _ensure_db()
    try:
        with _connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]

            week_rows = conn.execute("""
                SELECT status, processing_ms FROM requests
                WHERE timestamp >= datetime('now', '-7 days')
            """).fetchall()

        total_week   = len(week_rows)
        success_week = sum(1 for r in week_rows if r["status"] == "success")
        error_week   = sum(1 for r in week_rows if r["status"] == "error")
        avg_ms       = (
            int(sum(r["processing_ms"] for r in week_rows if r["status"] == "success")
                / max(success_week, 1))
        )
        success_rate = round(success_week / max(total_week, 1) * 100, 1)

        return {
            "total_all_time":        total,
            "total_this_week":       total_week,
            "success_count_week":    success_week,
            "error_count_week":      error_week,
            "success_rate_pct":      success_rate,
            "avg_processing_ms":     avg_ms,
        }
    except Exception as exc:
        logger.error("Failed to compute summary stats: %s", exc)
        return {}
