"""Keep the test suite away from the production database.

The repo's gitignored ``.env`` may hold ``MIE_PG_DSN`` for the hosted
(production) PostgreSQL database, and ``backend.app`` / ``backend.webapp``
call ``load_dotenv(override=False)`` when imported. Without this module, a
plain ``python -m pytest`` loaded that DSN and the PostgreSQL parity tests
created ``parity_*`` schemas in production (see the December 2026 audit
follow-up).

Two guarantees:

1. :func:`isolate_production_database` blanks ``MIE_PG_DSN`` and
   ``DATABASE_URL`` for the test process. It runs from ``tests/conftest.py``
   and ``tests/__init__.py`` before any backend module is imported, and
   because the variables already exist (empty), ``load_dotenv(override=False)``
   never refills them from ``.env``.
2. Live PostgreSQL tests take their DSN ONLY from :func:`pg_test_dsn`, which
   reads the dedicated ``MIE_TEST_PG_DSN`` and refuses any value equal to a
   production DSN (from the environment or ``.env``). Unset or refused means
   the tests skip.
"""
from __future__ import annotations

import os
from pathlib import Path

PRODUCTION_DSN_VARS = ("MIE_PG_DSN", "DATABASE_URL")
TEST_DSN_VAR = "MIE_TEST_PG_DSN"
SKIP_REASON = (f"live PostgreSQL tests need {TEST_DSN_VAR} pointing at a "
               "DISPOSABLE database (never production)")

_REPO_ROOT = Path(__file__).resolve().parents[1]
_captured: dict[str, str] = {}


def isolate_production_database() -> None:
    """Blank the production DSN variables for this process (idempotent)."""
    for var in PRODUCTION_DSN_VARS:
        value = os.environ.get(var, "")
        if value.strip():
            _captured.setdefault(var, value.strip())
        os.environ[var] = ""


def _dotenv_production_dsns() -> set[str]:
    env_file = _REPO_ROOT / ".env"
    if not env_file.is_file():
        return set()
    try:
        from dotenv import dotenv_values   # read-only: never touches os.environ
    except ImportError:  # pragma: no cover - dotenv is a hard dependency
        return set()
    values = dotenv_values(env_file)
    return {str(values.get(var) or "").strip() for var in PRODUCTION_DSN_VARS}


def known_production_dsns() -> set[str]:
    dsns = set(_captured.values()) | _dotenv_production_dsns()
    dsns |= {os.environ.get(var, "").strip() for var in PRODUCTION_DSN_VARS}
    return {d for d in dsns if d}


def pg_test_dsn() -> str | None:
    """The disposable test database DSN, or None (the caller must skip)."""
    dsn = os.environ.get(TEST_DSN_VAR, "").strip()
    if not dsn or dsn in known_production_dsns():
        return None
    return dsn
