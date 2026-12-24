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
    isolate_provider_credentials()
    isolate_serpapi_budget()


# SerpAPI budget settings. Production fails closed without an explicit
# monthly budget or a readable Account API allowance; the suite never calls
# the Account API, so legacy tests get a large explicit monthly budget, no
# pool-release hour and no reserve. Tests of the budget itself override these
# with mock.patch.dict. Values already set in .env are replaced too, so a
# developer's local configuration can never change test outcomes.
TEST_BUDGET_DEFAULTS = {
    "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "100000",
    "MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
    "MIE_SERPAPI_RESERVE": "0",
    "MIE_SERPAPI_SHARE_DJ": "", "MIE_SERPAPI_SHARE_INDUSTRY": "",
    "MIE_SERPAPI_SHARE_RADIO": "",
    "MIE_SERPAPI_ACCOUNT_URL": "", "MIE_SERPAPI_CACHE_TTL_DAYS": "",
    # Daily limit 8 and weekly 56 are the code defaults; the billing-cycle
    # day is unset (trailing 31 days). Blank so host env cannot leak in.
    "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "",
    "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "",
    "MIE_SERPAPI_BILLING_CYCLE_DAY": "",
    "MIE_RADIO_ASSESSMENT_ENFORCE": "",
}


class OfflineAccountFetcher:
    """Account API stand-in: the suite never contacts SerpAPI.

    Installed process-wide (module state survives ``clear=True`` env
    patches), so a test that wipes the budget env fails closed instead of
    attempting a live ``account.json`` request.
    """

    def fetch(self, url, timeout=None, **_kwargs):
        from crawler.http import FetchResult
        return FetchResult(url="https://serpapi.invalid/account.json",
                           error_kind="offline",
                           error_message="tests never call the Account API")


def isolate_serpapi_budget() -> None:
    for var, value in TEST_BUDGET_DEFAULTS.items():
        os.environ[var] = value
    from discovery import serpapi_budget
    serpapi_budget.set_account_fetcher(OfflineAccountFetcher())


# Live search-provider settings. When any of these is set, discovery selects
# a real, paid provider instead of the honest "unconfigured" one, so a key in
# the developer's shell (or in .env, via load_dotenv) used to fail the tests
# that assert the unconfigured behaviour, and could make real requests.
# Tests that need a configured provider set these explicitly (mock.patch.dict).
PROVIDER_CREDENTIAL_VARS = (
    "SERPAPI_API_KEY", "SERPAPI_BASE_URL",
    "DJS_SEARCH_API_KEY", "DJS_SEARCH_BASE_URL",
)


def isolate_provider_credentials() -> None:
    """Blank live search-provider credentials for this process (idempotent).

    Set to "" rather than deleted: python-dotenv's ``load_dotenv(override=
    False)`` only fills variables that are absent, so an empty value also
    stops ``.env`` from supplying them later.
    """
    for var in PROVIDER_CREDENTIAL_VARS:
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


# Hosted PostgreSQL providers. A test DSN pointing at one of these is
# refused even when it is not a known production DSN: tests create and drop
# schemas, so they must only ever reach a disposable local or CI database.
HOSTED_DB_SUFFIXES = (".supabase.co", ".supabase.com", ".rlwy.net",
                      ".railway.app", ".railway.internal")


def dsn_host(dsn: str) -> str:
    """The host part of a DSN (URL or key=value form), lower-cased."""
    try:
        from psycopg.conninfo import conninfo_to_dict
        return str(conninfo_to_dict(dsn).get("host") or "").lower()
    except Exception:
        import re
        match = re.search(r"@([^:/?]+)", dsn) or re.search(r"host=([^\s]+)", dsn)
        return match.group(1).lower() if match else ""


def is_hosted_dsn(dsn: str) -> bool:
    host = dsn_host(dsn)
    return any(host == s.lstrip(".") or host.endswith(s) for s in HOSTED_DB_SUFFIXES)


def pg_test_dsn() -> str | None:
    """The disposable test database DSN, or None (the caller must skip)."""
    dsn = os.environ.get(TEST_DSN_VAR, "").strip()
    if not dsn or dsn in known_production_dsns() or is_hosted_dsn(dsn):
        return None
    return dsn
