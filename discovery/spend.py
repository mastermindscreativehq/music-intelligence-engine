"""Discovery spend limits for paid SerpAPI search requests.

Limits (all enforced; see :mod:`discovery.serpapi_budget`):
- at most 8 search requests per run (``want`` may lower it, e.g. rotation);
- 1 retry per query (a retry is a request, so it counts everywhere);
- a daily limit, ``MIE_SERPAPI_DAILY_REQUEST_BUDGET`` (default 8);
- a rolling 168-hour window, ``MIE_SERPAPI_WEEKLY_REQUEST_BUDGET`` (default 56),
  counted on UTC timestamps at reservation time (the reservation itself is
  included: ``used + granted <= 56``);
- an absolute billing-cycle ceiling: the SerpAPI plan allowance (Account API)
  and/or ``MIE_SERPAPI_MONTHLY_REQUEST_BUDGET``, counted over the actual
  SerpAPI billing cycle (Account API ``plan_renewal_date``), never the
  calendar month;
- each category's share (dj / industry / radio) until the pool-release hour.
With no allowance source at all, every run is refused
(:class:`AllowanceUnknown`; fail closed).

The ledger is the existing ``discovery_jobs`` table. For SerpAPI-backed runs,
``queries_run`` holds the number of search requests issued. A run's full budget
is recorded when the run is queued or started, so jobs in flight count against
every window, and the final row replaces that reservation with the requests
actually issued. MIE counts every live attempt, even though SerpAPI bills only
successful searches. Cache hits issue no request and are not counted.

Rows whose provider is some other service are not counted. Queued or running
rows that do not yet name a provider are counted, which is the conservative
choice.

:func:`ledger_guard` serialises reserve-and-record: a process lock, plus a
PostgreSQL session advisory lock when the storage offers one, so several
server processes sharing one database cannot both spend the last request.
"""

from __future__ import annotations

import contextlib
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
SEARCH_REQUESTS_PER_UTC_DAY = 8  # == serpapi_budget.DEFAULT_DAILY_CAP
SPEND_PROVIDER = "serpapi_google"

LEDGER_LOCK = threading.Lock()
_LEDGER_SCAN_LIMIT = 1000
_SERPAPI_CLASSES = ("SerpApiSearchDjsProvider", "SerpApiSearchRadioProvider")


class SpendCapExceeded(RuntimeError):
    """A run was refused before any provider call: the search budget is spent."""


class AllowanceUnknown(SpendCapExceeded):
    """Fail closed: neither an env monthly budget nor a valid Account API
    allowance is available, so no live search may start."""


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
    from discovery.serpapi_budget import daily_cap
    return daily_cap()


class SpendLockTimeout(SpendCapExceeded):
    """The spend ledger lock could not be taken in time; the run is refused
    before any provider call (fail safe)."""


class SpendLockLost(SpendCapExceeded):
    """The database connection holding the cross-process spend lock was lost
    or replaced; the reservation is refused rather than written unguarded."""


DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0
_GUARD = threading.local()


def lock_timeout_seconds() -> float:
    """``MIE_SPEND_LOCK_TIMEOUT_SECONDS`` (default 10, minimum 0.1)."""
    raw = os.environ.get("MIE_SPEND_LOCK_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_LOCK_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(
            "MIE_SPEND_LOCK_TIMEOUT_SECONDS must be a number") from exc
    return max(0.1, value)


def _guard_active() -> bool:
    return bool(getattr(_GUARD, "active", False))


_NO_ACCOUNT = object()


def reserve_budget(repository, *, now: datetime | None = None,
                   category: str | None = None,
                   want: int | None = None,
                   account: Any = _NO_ACCOUNT) -> int:
    """Return this run's search budget, or raise :class:`SpendCapExceeded`.

    ``category`` is an organization type or budget category (dj / industry /
    radio); see :mod:`discovery.serpapi_budget` for the allowance, pacing and
    allocation rules. ``None`` draws on the whole daily pool (legacy callers).
    Raises :class:`AllowanceUnknown` when the allowance cannot be established.

    Callers must hold :func:`ledger_guard` across this call and the write that
    records the reservation. Inside the guard the SerpAPI Account API is
    never called: the quota snapshot the guard fetched BEFORE taking the locks
    is used (``account`` overrides it, e.g. in tests).
    """
    from discovery import serpapi_budget as sb
    if account is not _NO_ACCOUNT:
        state = sb.compute_state(repository, now=now, account=account,
                                 use_account=False)
    elif _guard_active():
        state = sb.compute_state(repository, now=now,
                                 account=getattr(_GUARD, "snapshot", None),
                                 use_account=False)
    else:
        state = sb.compute_state(repository, now=now)
    if category is None:
        label = "all categories"
        remaining = max(0, state.daily_total - sum(state.used_today.values()))
    else:
        cat = category if category in sb.CATEGORIES else sb.category_for(category)
        label = cat
        remaining = state.available[cat]
    if remaining <= 0:
        raise SpendCapExceeded(
            f"search budget for today (UTC) is spent for {label}: daily "
            f"total {state.daily_total} (limited by {state.limiting_factor}; "
            f"rolling 168 hours {state.used_rolling_168h}/"
            f"{state.weekly_allowance}, billing cycle {state.used_cycle}/"
            f"{state.cycle_allowance} since {state.cycle_start}), allocation "
            f"{state.allocation}, pooled={state.pooled}; no provider call "
            "was made")
    cap = SEARCH_REQUESTS_PER_RUN
    if want is not None:
        cap = min(cap, max(1, int(want)))
    return min(cap, remaining)


def _prefetch_quota():
    """Account API snapshot, fetched OUTSIDE every lock (cached; may be None).

    A network call to SerpAPI must never be made while holding the spend
    locks, so it happens here, before :func:`ledger_guard` locks anything.
    """
    from discovery import serpapi_budget as sb
    try:
        return sb.account_snapshot()
    except Exception:  # never let a quota check break the guard itself
        sb.logger.warning("serpapi account prefetch failed")
        return None


@contextlib.contextmanager
def ledger_guard(repository, *, timeout: float | None = None,
                 prefetch: bool = True):
    """Serialise reserve-and-record across threads AND processes.

    1. Fetch the SerpAPI quota snapshot first, outside all locks.
    2. Take the in-process ``LEDGER_LOCK`` (bounded wait).
    3. When the storage offers a cross-process lock (PostgreSQL advisory
       lock), take it too (bounded wait), so several server processes sharing
       one database cannot both spend the same remaining requests.

    The reservation read and its ledger write both happen inside, so the
    reservation stays atomic with respect to the snapshot. A lock that cannot
    be taken in time raises :class:`SpendLockTimeout`; a lost lock connection
    raises :class:`SpendLockLost`. Both are :class:`SpendCapExceeded`, so the
    run is refused before any provider call.

    ``prefetch=False`` skips step 1 (no Account API call): for ledger writes
    that reserve nothing, such as an administrator settling a reservation.
    """
    wait = lock_timeout_seconds() if timeout is None else float(timeout)
    snapshot = _prefetch_quota() if prefetch else None
    if not LEDGER_LOCK.acquire(timeout=wait):
        raise SpendLockTimeout(
            f"spend ledger busy for more than {wait:g}s; no provider call "
            "was made (retry later)")
    try:
        cross = getattr(repository, "spend_ledger_lock", None)
        ctx = cross(timeout_seconds=wait) if callable(cross) \
            else contextlib.nullcontext()
        with ctx:
            _GUARD.active = True
            _GUARD.snapshot = snapshot
            try:
                yield
            finally:
                _GUARD.active = False
                _GUARD.snapshot = None
    finally:
        LEDGER_LOCK.release()


def requests_issued(provider: Any, default: int) -> int:
    """Actual search requests a provider reports, or ``default`` if it has none."""
    value = getattr(provider, "requests_issued", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def note_requests_used(exc: BaseException, provider: Any) -> None:
    """Attach the provider's issued-request count to an exception that ends a
    run, so the failed-run ledger row keeps every attempt (see
    ``discovery.jobs.failed_run_requests``)."""
    issued = requests_issued(provider, default=0)
    prior = getattr(exc, "requests_used", 0)
    if not isinstance(prior, int) or isinstance(prior, bool):
        prior = 0
    try:
        setattr(exc, "requests_used", max(prior, issued))
    except Exception:  # exotic exception types without __dict__
        pass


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
