import os
from dotenv import load_dotenv

load_dotenv()

# xAI / Grok API (OpenAI-compatible)
XAI_API_KEY = os.environ.get("XAI_API_KEY", "")
XAI_BASE_URL = "https://api.x.ai/v1"
XAI_MODEL = os.environ.get("XAI_MODEL", "grok-4-1-fast")

# Gmail (inbound IMAP polling + outbound SMTP)
GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "")           # agent Gmail account
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "") # 16-char App Password (no spaces)
GMAIL_POLL_INTERVAL = int(os.environ.get("GMAIL_POLL_INTERVAL", "15"))  # seconds between polls

# Google Sheets
GOOGLE_SHEETS_ID = os.environ.get("GOOGLE_SHEETS_ID", "")
# Base64-encoded service account JSON (avoids multi-line env var issues)
GOOGLE_SERVICE_ACCOUNT_B64 = os.environ.get("GOOGLE_SERVICE_ACCOUNT_B64", "")
WINE_LIST_TAB = os.environ.get("WINE_LIST_TAB", "wine_list")

# Request logging database
# SQLite by default. For Render production, set DB_PATH to a path on a Persistent Disk
# (e.g. /data/requests.db) so logs survive deploys.
DB_PATH = os.environ.get("DB_PATH", "requests.db")

# Dashboard basic-auth password
# Protect /dashboard with HTTP Basic Auth. Username is always "admin".
# Set a strong value in the Render dashboard — never commit to repo.
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
