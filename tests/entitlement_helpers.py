"""Test helpers for the entitlement layer (auth.entitlements).

Directory reads (stations, DJs, industry targets) are entitlement-scoped:
signed-out callers get a contact-free teaser of the free pool, and records
default to ``vault_only``. Tests that exercise DATA behaviour (quality
filters, contracts, evidence) rather than access control therefore read as
an *operator*: a signed-in admin, who sees every record.

``as_operator(dispatch)`` wraps the stdlib dispatcher so a call that does not
pass ``headers`` runs as that operator. A call that passes ``headers``
explicitly (including ``headers=None``) is left exactly as written, so
anonymous assertions stay anonymous.
"""
from __future__ import annotations

import uuid

from auth.service import AuthService


def make_user(storage, email: str | None = None, *, plan: str = "free",
              is_admin: bool = False):
    """Create a user with *plan* / *is_admin* and a live session.

    Returns ``(user_row, headers)`` where ``headers`` carries the bearer.
    """
    auth = AuthService(storage)
    email = email or f"user-{uuid.uuid4().hex[:10]}@example.com"
    user = auth.create_user(email)
    storage.vault_update_user(user["user_id"],
                              {"plan": plan, "is_admin": bool(is_admin)})
    token = auth.create_session(user["user_id"])["session_token"]
    return (storage.auth_get_user_by_id(user["user_id"]),
            {"Authorization": f"Bearer {token}"})


def operator_headers(storage) -> dict:
    """Bearer headers for one cached admin operator per storage object."""
    cached = getattr(storage, "_test_operator_headers", None)
    if cached is None:
        _user, cached = make_user(storage, f"operator-{uuid.uuid4().hex[:8]}"
                                  "@example.com", plan="label", is_admin=True)
        storage._test_operator_headers = cached
    return dict(cached)


def as_operator(dispatch_fn):
    """Wrap ``backend.routes.dispatch`` to default to the admin operator."""
    def wrapped(service, method, path, *args, **kwargs):
        if "headers" not in kwargs:
            kwargs["headers"] = operator_headers(service)
        return dispatch_fn(service, method, path, *args, **kwargs)
    wrapped.__wrapped__ = dispatch_fn
    return wrapped
