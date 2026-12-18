"""Who is bootstrapped as an administrator.

Admins are normally granted through the audited ``PATCH /admin/users/{id}``
route. The bootstrap list only makes sure the operator account(s) named in
``MIE_ADMIN_EMAILS`` (comma-separated) are admins when they sign up or when
the database is migrated, so a fresh database is never left without one.

When ``MIE_ADMIN_EMAILS`` is unset the historical bootstrap address is used,
so existing deployments keep working unchanged. Setting the variable replaces
that default entirely. The bootstrap only ever GRANTS admin; it never revokes.
"""
from __future__ import annotations

import logging
import os

# Kept only as the default for deployments that have not set the variable.
# Do NOT remove until MIE_ADMIN_EMAILS is configured on every deployment
# (Railway included): without it a fresh database would have no admin.
_DEFAULT_BOOTSTRAP = ("mastermindscreativehq@gmail.com",)

_log = logging.getLogger("mie.auth.admins")
_warned_fallback = False

# PostgreSQL note: the bootstrap grant happens only when the account is first
# created (``auth_save_user`` inserts with ON CONFLICT DO NOTHING); there is no
# startup grant on PostgreSQL, unlike SQLite's migration step. Adding an
# existing user's e-mail to MIE_ADMIN_EMAILS therefore does NOT promote them
# in production; use the audited PATCH /api/v1/admin/users/{id} route.


def using_default_bootstrap() -> bool:
    """True while MIE_ADMIN_EMAILS is unset or empty (the fallback applies)."""
    raw = os.environ.get("MIE_ADMIN_EMAILS", "")
    return not any(e.strip() for e in raw.split(","))


def bootstrap_admin_emails() -> frozenset[str]:
    global _warned_fallback
    raw = os.environ.get("MIE_ADMIN_EMAILS", "")
    emails = {e.strip().lower() for e in raw.split(",") if e.strip()}
    if not emails and not _warned_fallback:
        _warned_fallback = True
        _log.warning(
            "MIE_ADMIN_EMAILS is not set: falling back to the built-in "
            "bootstrap admin address. Set MIE_ADMIN_EMAILS on this deployment "
            "so the fallback can be retired.")
    return frozenset(emails or _DEFAULT_BOOTSTRAP)


def is_bootstrap_admin(email) -> bool:
    return str(email or "").strip().lower() in bootstrap_admin_emails()
