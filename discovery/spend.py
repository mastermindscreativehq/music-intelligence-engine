"""Discovery spend limits for paid SerpAPI search requests.

Approved limits:
- at most 8 search requests per run;
- 1 retry per query (a retry is a request, so it counts toward the run and the
  day);
- at most 10 search requests per UTC day across every discovery path.

The daily ledger is the existing ``discovery_jobs`` table, so no schema change
is needed. For SerpAPI-backed runs, ``queries_run`` holds the number of search
requests issued. A run's full budget is recorded when the run is queued or
started, so jobs in flight count against the day, and the final row replaces
that reservation with the requests actually issued.

Rows whose provider is some other service are not counted. Queued or running
rows that do not yet name a provider are counted, which is the conservative
choice.

The lock below serialises reserve-and-record within one process. Several
server processes sharing one database would each need a database-level
reservation, which is not implemented.
"""

from __future__ import annotations

import threading
import uuid
import os
from datetime import datetime, timezone
from typing import Any

def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value


SEARCH_REQUESTS_PER_RUN = 8
SEARCH_RETRIES_PER_QUERY = 1
# Kept as the documented default/export for callers that import the constant.
SEARCH_REQUESTS_PER_UTC_DAY = 10
SPEND_PROVIDER = "serpapi_google"

LEDGER_LOCK = threading.Lock()
_LEDGER_SCAN_LIMIT = 1000
_SERPAPI_CLASSES = ("SerpApiSearchDjsProvider", "SerpApiSearchRadioProvider")


class SpendCapExceeded(RuntimeError):
    """A run was refused before any provider call: the search budget is spent."""


def utc_day(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def requests_recorded_on(repository, day: str) -> int:
    """Search requests recorded for one UTC day (ledger rows, newest first)."""
    total = 0
    rows = repository.list_discovery_jobs(limit=_LEDGER_SCAN_LIMIT)
    for row in rows:
        started = str(row.get("started_at") or "")[:10]
        if started < day:
            break  # the ledger is newest-first; nothing older can count today
        if started != day:
            continue
        provider = row.get("provider")
        if provider is not None and provider != SPEND_PROVIDER:
            continue
        total += int(row.get("queries_run") or 0)
    else:
        if len(rows) >= _LEDGER_SCAN_LIMIT:
            # Every scanned row was today and more may exist. Refuse rather
            # than undercount.
            raise SpendCapExceeded(
                "discovery ledger too large to verify today's spend; refusing "
                "to start a paid search run")
    return total


def daily_request_budget() -> int:
    """Read the daily cap at call time so runtime env changes take effect."""
    return _env_positive_int("MIE_SERPAPI_DAILY_REQUEST_BUDGET", 10)


def reserve_budget(repository, *, now: datetime | None = None) -> int:
    """Return this run's search budget, or raise :class:`SpendCapExceeded`.

    Callers must hold ``LEDGER_LOCK`` across this call and the write that
    records the reservation.
    """
    daily_limit = daily_request_budget()
    spent = requests_recorded_on(repository, utc_day(now))
    remaining = daily_limit - spent
    if remaining <= 0:
        raise SpendCapExceeded(
            f"daily search budget of {daily_limit} requests is "
            "spent for today (UTC); no provider call was made")
    return min(SEARCH_REQUESTS_PER_RUN, remaining)


def requests_issued(provider: Any, default: int) -> int:
    """Actual search requests a provider reports, or ``default`` if it has none."""
    value = getattr(provider, "requests_issued", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def provider_label(provider: Any) -> str:
    cls = type(provider).__name__
    return SPEND_PROVIDER if cls in _SERPAPI_CLASSES else cls


def sync_report(*, run_id: str, started_at: str, config: dict, status: str,
                provider: str | None, queries_run: int,
                completed_at: str | None = None, error: str | None = None,
                candidates: int = 0, ingested: int = 0, duplicates: int = 0,
                failures: int = 0) -> dict:
    return {
        "run_id": run_id,
        "organization_type": "dj",
        "config": dict(config),
        "provider": provider,
        "queries_run": int(queries_run),
        "candidates_found": int(candidates),
        "records_ingested": int(ingested),
        "duplicates": int(duplicates),
        "failures": int(failures),
        "status": status,
        "error": error,
        "started_at": started_at,
        "completed_at": completed_at,
    }


def open_sync_run(repository, budget: int, config: dict,
                  started_at: str) -> str:
    """Record a synchronous run as ``running`` with its reservation.

    Caller holds ``LEDGER_LOCK``. Returns the new run id.
    """
    run_id = "job_" + uuid.uuid4().hex[:24]
    repository.record_discovery_job(sync_report(
        run_id=run_id, started_at=started_at, config=config,
        status="running", provider=None, queries_run=budget))
    return run_id
