"""
Flask entry point.

At startup:
  1. Validates all tenant logos exist (hard fail if any are missing)
  2. Starts the Gmail IMAP poller in a background daemon thread

The Flask app exposes:
  /health     — health check for Render.com uptime monitoring
  /dashboard  — password-protected admin view of pipeline activity

Gunicorn must be run with --workers 1 to prevent duplicate poller threads.
"""

import functools
import logging
import os
import sys

from flask import Flask, jsonify, render_template, request, Response

# ── Startup validation ────────────────────────────────────────────────────────
from services.tenant_service import validate_all_logos

try:
    validate_all_logos()
except FileNotFoundError as e:
    print(f"FATAL: {e}", file=sys.stderr)
    sys.exit(1)

# ── App setup ─────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# ── Start Gmail poller ────────────────────────────────────────────────────────
from services.gmail_poller import start_poller
start_poller()


# ── Auth helper ───────────────────────────────────────────────────────────────

def _require_auth(f):
    """HTTP Basic Auth decorator. Username: admin, Password: DASHBOARD_PASSWORD env var."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        from config.settings import DASHBOARD_PASSWORD
        if not DASHBOARD_PASSWORD:
            return Response(
                "Dashboard is disabled — set DASHBOARD_PASSWORD env var to enable.",
                status=503,
            )
        auth = request.authorization
        if not auth or auth.username != "admin" or auth.password != DASHBOARD_PASSWORD:
            return Response(
                "Authentication required.",
                status=401,
                headers={"WWW-Authenticate": 'Basic realm="Sell Sheet Dashboard"'},
            )
        return f(*args, **kwargs)
    return decorated


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/health", methods=["GET"])
def health():
    """Health check for Render.com uptime monitoring."""
    return jsonify({"status": "ok"}), 200


@app.route("/dashboard", methods=["GET"])
@_require_auth
def dashboard():
    """Password-protected admin dashboard showing pipeline activity."""
    from services.db_service import get_recent_requests, get_summary_stats
    import json

    stats = get_summary_stats()
    rows  = get_recent_requests(limit=100)

    # Parse JSON fields for template rendering
    for row in rows:
        try:
            row["wines_requested_list"] = json.loads(row.get("wines_requested", "[]"))
        except (ValueError, TypeError):
            row["wines_requested_list"] = []
        try:
            row["wines_not_found_list"] = json.loads(row.get("wines_not_found", "[]"))
        except (ValueError, TypeError):
            row["wines_not_found_list"] = []

    return render_template("dashboard.html", stats=stats, rows=rows)


# ── Dev entry point ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
