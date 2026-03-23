"""
Tenant service — resolves a sender's email address to the correct distributor
(tenant) config and rep profile from config/tenants.json.

Each tenant is a completely separate distributor with:
  - Their own logo (assets/logos/{tenant_id}/logo.png)
  - Their own Google Sheet (unique google_sheets_id)
  - Their own list of authorized sales reps (by email address)

Adding a new distributor requires only editing tenants.json + adding their logo.
"""

import json
import logging
import os

logger = logging.getLogger(__name__)

_TENANTS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "tenants.json")
_PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))

_tenants_cache: list[dict] | None = None


def resolve_tenant(sender_email: str) -> tuple[dict, dict]:
    """
    Find the tenant and rep for a given sender email address.

    Args:
        sender_email: bare email address (e.g. "sarah@pacificcrestwine.com")

    Returns:
        (tenant_config, rep_config) — both are dicts from tenants.json

    Raises:
        UnregisteredSenderError: if the email is not registered under any tenant
    """
    tenants = _load_tenants()
    email_lower = sender_email.lower().strip()

    for tenant in tenants:
        for rep in tenant.get("reps", []):
            if rep.get("email", "").lower().strip() == email_lower:
                logger.info(
                    "Resolved sender %s → tenant '%s' rep '%s'",
                    sender_email,
                    tenant["id"],
                    rep["name"],
                )
                return tenant, rep

    raise UnregisteredSenderError(
        f"Email '{sender_email}' is not registered in any tenant. "
        "Contact your administrator to be added to tenants.json."
    )


def validate_all_logos() -> None:
    """
    Check that every tenant's logo file exists on disk.
    Called once at app startup — raises FileNotFoundError on the first missing logo.
    This prevents a cryptic crash mid-request for the first email from a broken tenant.
    """
    tenants = _load_tenants()
    for tenant in tenants:
        logo_filename = tenant.get("logo_filename", "")
        if not logo_filename:
            raise FileNotFoundError(
                f"Tenant '{tenant['id']}' has no logo_filename set in tenants.json"
            )
        logo_path = os.path.join(_PROJECT_ROOT, logo_filename)
        if not os.path.exists(logo_path):
            raise FileNotFoundError(
                f"Logo for tenant '{tenant['id']}' not found at: {logo_path}\n"
                f"Add the file at assets/logos/{tenant['id']}/logo.png"
            )
    logger.info("All %d tenant logo(s) validated OK", len(tenants))


def get_all_tenants() -> list[dict]:
    """Return the full list of tenants (for admin/diagnostic use)."""
    return _load_tenants()


def _load_tenants() -> list[dict]:
    """Load and cache tenants.json. Cache is reset per process (hot-reload safe)."""
    global _tenants_cache
    if _tenants_cache is not None:
        return _tenants_cache

    if not os.path.exists(_TENANTS_FILE):
        raise FileNotFoundError(
            f"tenants.json not found at {_TENANTS_FILE}. "
            "Create it using config/tenants.json as a template."
        )

    with open(_TENANTS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    tenants = data.get("tenants", [])
    if not tenants:
        logger.warning("tenants.json exists but contains no tenants")

    _tenants_cache = tenants
    logger.info("Loaded %d tenant(s) from tenants.json", len(tenants))
    return _tenants_cache


class UnregisteredSenderError(Exception):
    """Raised when a sender's email is not registered under any tenant."""
    pass
