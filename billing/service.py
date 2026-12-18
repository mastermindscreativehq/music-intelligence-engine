"""Provider-independent billing state (placeholder until a provider is chosen).

No payment provider is integrated. :func:`active_provider` therefore returns
``None``, ``GET /api/v1/plan`` reports ``billing_configured: false``, and no
checkout or webhook endpoint accepts payments. See ``billing/README.md`` for
the recommended provider architecture awaiting the owner's decision.
"""
from __future__ import annotations


def active_provider():
    """The configured payment provider adapter, or None (always None today)."""
    return None
