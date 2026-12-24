"""SerpAPI allowance, billing cycle, weekly operating window and allocation.

This module answers one question before any live search: *how many SerpAPI
requests may this category still issue today?* It never issues a search.

Three limits, all enforced together (the smallest wins)
-------------------------------------------------------
1. Daily limit      ``MIE_SERPAPI_DAILY_REQUEST_BUDGET`` (default 8).
2. Rolling window  ``MIE_SERPAPI_WEEKLY_REQUEST_BUDGET`` (default 56) in ANY
                    rolling 168-hour window (a true sliding window on UTC
                    timestamps, not calendar days; see below).
3. Billing cycle    the absolute ceiling for the SerpAPI billing cycle. Weekly
                    pacing or unused quota can never push spend past it.

Billing-cycle allowance (fail closed)
-------------------------------------
* ``MIE_SERPAPI_MONTHLY_REQUEST_BUDGET`` - allowance per BILLING CYCLE (the
  historical name is kept). When the Account API is also readable, the
  smaller of the two applies.
* SerpAPI Account API (``account.json``; documented as free and not counted
  toward the quota): ``searches_per_month`` (plan allowance),
  ``plan_searches_left`` (remaining) and ``plan_renewal_date``. Only these
  whitelisted fields are parsed; the response's ``api_key`` and
  ``account_email`` are never logged, stored or returned.
* Neither available -> :class:`AllowanceUnknown` (a ``SpendCapExceeded``):
  no live search starts.

Billing-cycle window (usage is counted from the cycle start)
------------------------------------------------------------
1. Account API ``plan_renewal_date`` -> cycle = [renewal - 1 month, renewal)
   in UTC days: the previous renewal day is the first day counted and the
   renewal day itself already belongs to the NEXT cycle. Rolled forward if a
   cached renewal date has already passed.
2. Else ``MIE_SERPAPI_BILLING_CYCLE_DAY`` (1-31) -> cycle starts on that day
   of the month (clamped to short months).
3. Else the TRAILING 31 DAYS. Any real cycle (<= 31 days) lies inside that
   window, so this over-counts rather than under-counts: conservative.

Accounting
----------
MIE counts every live attempt (retries and errors included) even though
SerpAPI bills only successful searches. Usage is the sum of
``discovery_jobs.queries_run`` for SerpAPI rows, which already includes
in-flight reservations. Cache hits issue no request and cost nothing.

Rolling 168-hour window (evaluated at reservation time ``t``, UTC)
-----------------------------------------------------------------
The window is the half-open interval ``(t - 168h, t]`` on UTC timestamps,
extended forward for clock skew. A FINISHED row's window timestamp is its
``completed_at``; it counts when that timestamp is STRICTLY AFTER
``t - 168h``:

* ``used_window = sum(queries_run of finished rows with completed_at >
  t - 168h) + sum(queries_run of EVERY unfinished row)``. A row stamped
  exactly ``t - 168h`` is outside; one microsecond later is inside. Rows
  stamped after ``t`` (clock skew between processes) also count
  (conservative). A row whose timestamp cannot be parsed always counts.
* Using ``completed_at`` keeps a run in the window until 168 hours after it
  finished, i.e. after its last possible search, so every 168-hour period
  that contains one of its searches sees it at every later reservation. No
  run length is assumed: finished rows are read by ``completed_at``, not by
  ``started_at``.
* An UNFINISHED reservation (``completed_at`` empty: queued, running, or
  stranded by a process restart) has uncertain usage, so it counts at its
  full reserved ``queries_run`` in every window, regardless of age, until it
  finishes or an administrator settles it with a verified actual count
  (:meth:`settle_discovery_reservation`; never automatic). A settled row is
  stamped ``completed_at = settlement time`` and counts its verified count
  for the next 168 hours: never less than its real usage.
* ``weekly_room = weekly_allowance - used_window``. A reservation is granted
  at most ``weekly_room`` (inside :func:`discovery.spend.ledger_guard`, so
  the read and the write of the reservation are atomic across processes):
  ``used_window + granted <= weekly_allowance`` always holds.

Daily total (deterministic integers)
------------------------------------
* ``cycle_room  = cycle_allowance - used(cycle start .. yesterday)``; with the
  Account API also ``searches_left + used_today - reserve`` (smaller wins)
* ``window_room_as_day_total = weekly_room + used_today`` (today's rows are
  always inside the window)
* ``D = max(0, min(daily_limit, window_room_as_day_total, cycle_room))``

What can still start now is ``D - used_today``, which is never more than
``weekly_room``, the daily room or the cycle room. ``D`` is recomputed at
every reservation, so window room that frees up during the day (usage older
than 168 hours) becomes available as soon as it leaves the window.

Key cutover (SerpAPI key rotation)
----------------------------------
A new key has its own allowance, so usage that finished under the old key must
not consume it. An administrator records the rotation once
(``serpapi_key_cutovers``; append-only, audited). While the key in
``SERPAPI_API_KEY`` is the one that cutover names (compared by a truncated
one-way fingerprint; the key is never stored or logged):

* a row that FINISHED strictly before ``cutover_at`` counts in none of the
  three MIE limits. Its record is never changed;
* everything else counts exactly as before: EVERY unfinished reservation,
  whatever its age, and any run that finished (or was settled) at or after the
  cutover, even if it started earlier;
* ``searches_left - reserve`` stays an independent ceiling, and searches that
  SerpAPI may not have counted yet (unfinished, or finished after the
  snapshot) are subtracted from it;
* when the Account API is unavailable, the count verified at the cutover minus
  the reserve minus everything counted since is a further ceiling until that
  key's allowance renews.

Startup records when each key was first seen running. A ``cutover_at`` later
than that would hide searches the new key already made, so it is refused
unless it carries its own audited ``late_reason``.

No cutover on record -> none of this applies. A cutover naming a different key
(rolled back, or rotated again without a new cutover) is ignored, so ALL usage
counts: the conservative direction.

Category allocation
-------------------
Weights ``MIE_SERPAPI_SHARE_DJ|INDUSTRY|RADIO`` (integers >= 0, default 1).
``base_c = D * w_c // W``; the remainder goes one-by-one to the categories
with the largest fractional part ``D * w_c % W``, ties broken in the fixed
order dj, industry, radio. Before ``MIE_SERPAPI_POOL_RELEASE_HOUR`` (UTC,
0-24, default 18; 24 = never) a category may use only ``alloc_c - used_c``;
from that hour, ``D - used_total``.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlencode

logger = logging.getLogger("mie.discovery.serpapi_budget")

CATEGORIES = ("dj", "industry", "radio")  # also the tie-break order
SPEND_PROVIDER = "serpapi_google"
DEFAULT_DAILY_CAP = 8
DEFAULT_WEEKLY_BUDGET = 56
WINDOW_HOURS = 168
ROLLING_WINDOW = timedelta(hours=WINDOW_HOURS)
FALLBACK_CYCLE_DAYS = 31
DEFAULT_RESERVE = 5
DEFAULT_RELEASE_HOUR = 18
DEFAULT_ACCOUNT_CACHE_SECONDS = 600
DEFAULT_ACCOUNT_URL = "https://serpapi.com/account.json"

# Account API fields MIE reads. Everything else (api_key, account_email,
# account_id, plan prices) is dropped on parse.
_ACCOUNT_INT_FIELDS = ("searches_per_month", "plan_searches_left",
                       "total_searches_left", "this_month_usage",
                       "account_rate_limit_per_hour")


class BudgetConfigError(ValueError):
    """An env setting for the budget is malformed."""


def _spend_cap_exceeded():
    from discovery.spend import SpendCapExceeded
    return SpendCapExceeded


def category_for(organization_type: str | None) -> str:
    org = (organization_type or "").strip().lower()
    if org == "dj":
        return "dj"
    if org in ("radio", "station"):
        return "radio"
    return "industry"


# -- env -----------------------------------------------------------------------

def _env_int(name: str, default: int | None, *, lo: int = 0,
             hi: int | None = None) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise BudgetConfigError(f"{name} must be an integer") from exc
    if value < lo or (hi is not None and value > hi):
        bound = f"between {lo} and {hi}" if hi is not None else f">= {lo}"
        raise BudgetConfigError(f"{name} must be {bound}")
    return value


def daily_cap() -> int:
    return _env_int("MIE_SERPAPI_DAILY_REQUEST_BUDGET", DEFAULT_DAILY_CAP, lo=1)


def weekly_budget() -> int:
    return _env_int("MIE_SERPAPI_WEEKLY_REQUEST_BUDGET", DEFAULT_WEEKLY_BUDGET,
                    lo=0)


def monthly_budget_env() -> int | None:
    """Allowance per billing cycle from env (historical name), or None."""
    return _env_int("MIE_SERPAPI_MONTHLY_REQUEST_BUDGET", None, lo=0)


def billing_cycle_day() -> int | None:
    return _env_int("MIE_SERPAPI_BILLING_CYCLE_DAY", None, lo=1, hi=31)


def reserve() -> int:
    return _env_int("MIE_SERPAPI_RESERVE", DEFAULT_RESERVE, lo=0)


def release_hour() -> int:
    return _env_int("MIE_SERPAPI_POOL_RELEASE_HOUR", DEFAULT_RELEASE_HOUR,
                    lo=0, hi=24)


def weights() -> dict[str, int]:
    out = {c: _env_int(f"MIE_SERPAPI_SHARE_{c.upper()}", 1, lo=0)
           for c in CATEGORIES}
    if sum(out.values()) <= 0:
        raise BudgetConfigError(
            "at least one MIE_SERPAPI_SHARE_* weight must be positive")
    return out


# -- Account API ---------------------------------------------------------------

@dataclass(frozen=True)
class AccountSnapshot:
    searches_per_month: int | None
    searches_left: int | None
    this_month_usage: int | None
    rate_limit_per_hour: int | None
    renewal_date: str | None          # YYYY-MM-DD, or None
    fetched_at: str

    def to_dict(self) -> dict:
        return asdict(self)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _as_date(value: Any) -> str | None:
    """A YYYY-MM-DD date (a datetime prefix is accepted), else None."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def parse_account_payload(body: str | bytes | None,
                          fetched_at: str | None = None) -> AccountSnapshot | None:
    """Whitelisted parse of an ``account.json`` body; None when unusable.

    Never returns or logs anything but the quota fields and renewal date.
    """
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    fields = {k: _as_int(payload.get(k)) for k in _ACCOUNT_INT_FIELDS}
    left = fields["plan_searches_left"]
    if left is None:
        left = fields["total_searches_left"]
    if left is None or left < 0:
        return None
    return AccountSnapshot(
        searches_per_month=fields["searches_per_month"],
        searches_left=left,
        this_month_usage=fields["this_month_usage"],
        rate_limit_per_hour=fields["account_rate_limit_per_hour"],
        renewal_date=_as_date(payload.get("plan_renewal_date")),
        fetched_at=fetched_at or datetime.now(timezone.utc).isoformat(),
    )


_account_lock = threading.Lock()
_account_cache: dict[str, Any] = {"snapshot": None, "at": 0.0}
_account_fetcher: Any = None


def set_account_fetcher(fetcher: Any) -> None:
    """Inject the fetcher used for ``account.json`` (tests); resets the cache."""
    global _account_fetcher
    with _account_lock:
        _account_fetcher = fetcher
        _account_cache["snapshot"] = None
        _account_cache["at"] = 0.0


def reset_account_cache() -> None:
    with _account_lock:
        _account_cache["snapshot"] = None
        _account_cache["at"] = 0.0


def cached_account_snapshot() -> AccountSnapshot | None:
    """The last good Account API snapshot, without any network call (page
    views use this so a dashboard refresh never contacts SerpAPI)."""
    with _account_lock:
        return _account_cache["snapshot"]


def _default_fetcher():
    from crawler.http import StdlibHttpFetcher
    return StdlibHttpFetcher(
        timeout_seconds=10, max_bytes=200_000,
        user_agent="MusicIntelligenceEngine/0.5 (+quota check)",
        respect_robots=False, allowed_content_types=("application/json",))


def account_snapshot(*, force: bool = False,
                     clock: Callable[[], float] = time.monotonic
                     ) -> AccountSnapshot | None:
    """The cached Account API quota snapshot, or None when unavailable.

    The API key travels only in the outbound query string. Failures are
    logged by kind only; the URL (which carries the key) and the body are
    never logged.
    """
    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key:
        return None
    ttl = _env_int("MIE_SERPAPI_ACCOUNT_CACHE_SECONDS",
                   DEFAULT_ACCOUNT_CACHE_SECONDS, lo=0)
    with _account_lock:
        cached = _account_cache["snapshot"]
        if (not force and cached is not None
                and clock() - _account_cache["at"] < ttl):
            return cached
        fetcher = _account_fetcher or _default_fetcher()
        base = (os.environ.get("MIE_SERPAPI_ACCOUNT_URL", "").strip()
                or DEFAULT_ACCOUNT_URL)
        sep = "&" if "?" in base else "?"
        url = f"{base}{sep}{urlencode({'api_key': api_key})}"
        try:
            result = fetcher.fetch(url, timeout=10)
        except Exception as exc:  # never log the URL: it carries the key
            logger.warning("serpapi account check failed: %s",
                           type(exc).__name__)
            return None
        if not getattr(result, "ok", False):
            logger.warning("serpapi account check failed: kind=%s status=%s",
                           getattr(result, "error_kind", None),
                           getattr(result, "status", None))
            return None
        snapshot = parse_account_payload(getattr(result, "body", None))
        if snapshot is None:
            logger.warning("serpapi account check returned no usable quota")
            return None
        _account_cache["snapshot"] = snapshot
        _account_cache["at"] = clock()
        return snapshot


# -- key cutover -----------------------------------------------------------------

def key_fingerprint(api_key: str | None) -> str | None:
    """First 12 hex characters of SHA-256(key): identifies a key without
    revealing it. None when there is no key."""
    key = (api_key or "").strip()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12] if key else None


def active_key_fingerprint() -> str | None:
    return key_fingerprint(os.environ.get("SERPAPI_API_KEY"))


def note_active_key(repository) -> None:
    """At startup: remember when this key was first seen running, so a cutover
    cannot quietly be dated later. Never blocks startup: without the note, a
    cutover needs an explicit ``late_reason``."""
    fingerprint = active_key_fingerprint()
    note = getattr(repository, "note_serpapi_key_first_seen", None)
    if fingerprint is None or not callable(note):
        return
    try:
        note(fingerprint)
    except Exception as exc:
        logger.warning("could not record when the SerpAPI key was first "
                       "seen: %s", type(exc).__name__)


@dataclass(frozen=True)
class KeyCutover:
    cutover_id: str
    at: datetime
    fingerprint: str
    searches_left: int           # verified by the Account API at the cutover
    renewal_date: str | None

    def excludes(self, entry: "LedgerEntry") -> bool:
        """Only usage that FINISHED before the cutover. Unfinished rows and
        rows with an unreadable finish time always count."""
        return (not entry.unfinished and entry.window_ts is not None
                and entry.window_ts < self.at)


def load_cutover(repository, now: datetime
                 ) -> tuple[KeyCutover | None, dict | None]:
    """``(cutover to apply, description)``; ``(None, None)`` if none exists."""
    read = getattr(repository, "latest_serpapi_key_cutover", None)
    row = read() if callable(read) else None
    if not isinstance(row, dict):
        return None, None
    info = {"cutover_id": row.get("cutover_id"),
            "cutover_at": row.get("cutover_at"),
            "key_fingerprint": row.get("key_fingerprint"),
            "applied": False, "excluded_requests": 0}
    at = parse_utc(row.get("cutover_at"))
    if row.get("key_fingerprint") != active_key_fingerprint():
        info["not_applied_because"] = (
            "the configured SerpAPI key is not the key this cutover names; "
            "all recorded usage is counted")
        return None, info
    if at is None or at > now:
        info["not_applied_because"] = "the cutover time has not been reached"
        return None, info
    info["applied"] = True
    return KeyCutover(str(row["cutover_id"]), at, row["key_fingerprint"],
                      int(row["account_searches_left"]),
                      row.get("account_renewal_date")), info


def _not_yet_billed(entries: list["LedgerEntry"], fetched_at: str) -> int:
    """Requests SerpAPI's ``searches_left`` may not reflect yet: unfinished
    rows and rows that finished at or after the snapshot."""
    seen = parse_utc(fetched_at)
    return sum(e.requests for e in entries
               if e.window_ts is None or seen is None or e.window_ts >= seen)


# -- billing cycle ---------------------------------------------------------------

def _add_months(anchor: date, months: int, day: int | None = None) -> date:
    """``anchor`` shifted by ``months``, on ``day`` (default anchor.day),
    clamped to the month's length (Jan 31 + 1 month -> Feb 28/29)."""
    index = anchor.year * 12 + (anchor.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day or anchor.day, last))


@dataclass(frozen=True)
class BillingCycle:
    start: date                 # first day counted (inclusive)
    end: date | None            # renewal day (exclusive); None = trailing
    source: str                 # account_renewal_date | env_cycle_day | trailing_31_days


def billing_cycle(today: date, *, renewal_date: str | None = None,
                  cycle_day: int | None = None) -> BillingCycle:
    """The billing cycle containing ``today`` (see module docstring)."""
    if renewal_date:
        renewal = date.fromisoformat(renewal_date)
        day = renewal.day
        k = 0
        # Roll forward past a renewal that already happened (stale cache)...
        while today >= _add_months(renewal, k, day):
            k += 1
        # ...or back while the cycle would start in the future.
        while today < _add_months(renewal, k - 1, day):
            k -= 1
        return BillingCycle(_add_months(renewal, k - 1, day),
                            _add_months(renewal, k, day),
                            "account_renewal_date")
    if cycle_day:
        start = _add_months(today.replace(day=1), 0, cycle_day)
        if today < start:
            start = _add_months(today.replace(day=1), -1, cycle_day)
        end = _add_months(start.replace(day=1), 1, cycle_day)
        return BillingCycle(start, end, "env_cycle_day")
    return BillingCycle(today - timedelta(days=FALLBACK_CYCLE_DAYS - 1), None,
                        "trailing_31_days")


# -- ledger reads --------------------------------------------------------------

_SCAN_LIMIT = 5000


def parse_utc(value: Any) -> datetime | None:
    """A ledger timestamp as an aware UTC datetime (naive = UTC), or None."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


@dataclass
class LedgerEntry:
    """One SerpAPI ledger row as the budget sees it."""
    day: str                     # UTC day of ``started_at`` (daily / cycle)
    category: str
    requests: int
    # completed_at; None = always counted (unfinished or unparseable)
    window_ts: datetime | None
    unfinished: bool = False     # no completed_at: an unsettled reservation
    run_id: str | None = None
    started_ts: datetime | None = None


def _budget_rows(repository, started_since: str,
                 completed_since: str) -> list[dict]:
    """Ledger rows for the budget; refuses (never undercounts) past the cap."""
    query = getattr(repository, "list_discovery_jobs_for_budget", None)
    if callable(query):
        rows = query(started_since=started_since,
                     completed_since=completed_since, limit=_SCAN_LIMIT)
    else:
        # Storage without the budget query (test doubles): read everything;
        # the exact filtering below is identical.
        rows = repository.list_discovery_jobs(limit=_SCAN_LIMIT)
    if len(rows) >= _SCAN_LIMIT:
        raise _spend_cap_exceeded()(
            "discovery ledger too large to verify the SerpAPI spend window; "
            "refusing to start a paid search run")
    return rows


def ledger_entries(repository, since: date, *,
                   window_start: datetime | None = None) -> list[LedgerEntry]:
    """SerpAPI ledger rows the budget needs (see the module docstring).

    Reads, through the storage's ``list_discovery_jobs_for_budget`` (the same
    SQL on SQLite and PostgreSQL): rows started on/after ``since`` (UTC day),
    EVERY unfinished reservation whatever its age, and finished rows whose
    ``completed_at`` is on/after ``window_start``'s UTC day. There is no
    newest-first early stop, so a run of any length is found. Rows naming
    another provider are skipped; rows without a provider yet
    (queued/running reservations) count.
    """
    since_s = since.isoformat()
    completed_since = (window_start.date().isoformat()
                       if window_start is not None else since_s)
    out: list[LedgerEntry] = []
    for row in _budget_rows(repository, since_s, completed_since):
        provider = row.get("provider")
        if provider is not None and provider != SPEND_PROVIDER:
            continue
        started_raw = row.get("started_at")
        started_ts = parse_utc(started_raw)
        started = (started_ts.date().isoformat() if started_ts is not None
                   else str(started_raw or "")[:10])
        completed_raw = row.get("completed_at")
        unfinished = completed_raw is None or str(completed_raw).strip() == ""
        window_ts = None if unfinished else parse_utc(completed_raw)
        if window_ts is not None and started_ts and window_ts < started_ts:
            window_ts = started_ts            # never earlier than the start
        out.append(LedgerEntry(
            day=started, category=category_for(row.get("organization_type")),
            requests=int(row.get("queries_run") or 0), window_ts=window_ts,
            unfinished=unfinished, run_id=row.get("run_id"),
            started_ts=started_ts))
    return out


def usage_by_day(repository, since: date) -> dict[str, dict[str, int]]:
    """``{YYYY-MM-DD: {category: requests}}`` for SerpAPI rows since ``since``
    (UTC day of ``started_at``)."""
    return _by_day(ledger_entries(repository, since))


def _by_day(entries: list[LedgerEntry]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for e in entries:
        bucket = out.setdefault(e.day, {c: 0 for c in CATEGORIES})
        bucket[e.category] += e.requests
    return out


@dataclass
class RollingWindow:
    """Usage in the rolling 168-hour window ``(end - 168h, end]``."""
    start: datetime              # finished rows count when completed_at > start
    end: datetime                # the reservation time
    used: int
    room: int                    # allowance - used (may be negative)
    next_release_at: datetime | None   # oldest counted usage leaves the window
    frees_at: datetime | None    # first moment room >= 1 (None if room >= 1
                                 # now, or if only settlement can free it)
    unsettled_reservations: int = 0    # unfinished rows holding requests
    unsettled_requests: int = 0        # their reserved requests (all counted)
    oldest_unsettled_started_at: datetime | None = None
    blocked_until_settled: bool = False  # room < 1 and expiry cannot free it


def rolling_window(entries: list[LedgerEntry], now: datetime,
                   allowance: int) -> RollingWindow:
    """Exact rolling-window usage at ``now`` (see the module docstring)."""
    start = now - ROLLING_WINDOW
    counted = [e for e in entries if e.requests
               and (e.window_ts is None or e.window_ts > start)]
    used = sum(e.requests for e in counted)
    unsettled = [e for e in counted if e.unfinished]
    oldest = min((e.started_ts for e in unsettled if e.started_ts),
                 default=None)
    timed = sorted((e for e in counted if e.window_ts is not None),
                   key=lambda e: e.window_ts)
    next_release = (timed[0].window_ts + ROLLING_WINDOW) if timed else None
    frees_at = None
    blocked_until_settled = False
    if used >= allowance:
        need = used - allowance + 1        # requests that must leave the window
        freed = 0
        for e in timed:
            freed += e.requests
            if freed >= need:
                frees_at = e.window_ts + ROLLING_WINDOW
                break
        else:
            # Unfinished/unparseable usage never ages out: only settlement
            # (or the run finishing) can make room.
            blocked_until_settled = True
    return RollingWindow(start=start, end=now, used=used,
                         room=allowance - used,
                         next_release_at=next_release, frees_at=frees_at,
                         unsettled_reservations=len(unsettled),
                         unsettled_requests=sum(e.requests for e in unsettled),
                         oldest_unsettled_started_at=oldest,
                         blocked_until_settled=blocked_until_settled)


def _sum_days(daily: dict, start: date, end_inclusive: date) -> int:
    lo, hi = start.isoformat(), end_inclusive.isoformat()
    return sum(sum(cats.values()) for day, cats in daily.items()
               if lo <= day <= hi)


# -- allocation ----------------------------------------------------------------

def allocate(total: int, w: dict[str, int]) -> dict[str, int]:
    """Deterministic integer split of ``total`` by weights (largest remainder)."""
    wsum = sum(w[c] for c in CATEGORIES)
    base = {c: total * w[c] // wsum for c in CATEGORIES}
    frac = {c: total * w[c] % wsum for c in CATEGORIES}
    left = total - sum(base.values())
    order = sorted(CATEGORIES, key=lambda c: (-frac[c], CATEGORIES.index(c)))
    for c in order[:left]:
        base[c] += 1
    return base


@dataclass
class BudgetState:
    day: str
    source: str                      # allowance: env_cycle | account_api | env+account
    cycle_allowance: int | None      # ceiling used (None = Account API remaining only)
    plan_allowance: int | None       # Account API searches_per_month
    env_allowance: int | None        # MIE_SERPAPI_MONTHLY_REQUEST_BUDGET
    cycle_start: str
    cycle_end: str | None
    cycle_source: str
    used_cycle: int
    cycle_room_start_of_day: int
    weekly_allowance: int            # per rolling 168-hour window
    used_rolling_168h: int           # usage with window timestamp > window_start
    weekly_room_now: int             # allowance - used (never negative)
    window_start: str                # ISO UTC; rows count when STRICTLY after
    window_end: str                  # ISO UTC; the evaluation time
    window_next_release_at: str | None   # oldest counted usage leaves
    weekly_frees_at: str | None      # when room >= 1 again (None: room now)
    unsettled_reservations: int      # unfinished reservations (always counted)
    unsettled_requests: int          # their reserved requests
    oldest_unsettled_started_at: str | None
    blocked_until_settled: bool      # only settlement can free window room
    daily_cap: int
    daily_total: int
    weights: dict[str, int]
    allocation: dict[str, int]
    used_today: dict[str, int]
    release_hour: int
    pooled: bool
    available: dict[str, int]
    limiting_factor: str
    account: dict | None = None
    notes: list[str] = field(default_factory=list)
    key_cutover: dict | None = None  # None: no cutover on record

    def to_dict(self) -> dict:
        return asdict(self)


def compute_state(repository, *, now: datetime | None = None,
                  account: AccountSnapshot | None = None,
                  use_account: bool = True) -> BudgetState:
    """Full budget picture for the UTC day. Raises ``AllowanceUnknown``."""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today = moment.date()
    cap = daily_cap()
    weekly = weekly_budget()
    w = weights()
    hour = release_hour()
    env_allowance = monthly_budget_env()
    snap = account if account is not None else (
        account_snapshot() if use_account else None)
    if env_allowance is None and snap is None:
        from discovery.spend import AllowanceUnknown
        raise AllowanceUnknown(
            "SerpAPI allowance is unknown: set "
            "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET or make the SerpAPI "
            "Account API reachable; no live search was started")
    notes: list[str] = []
    plan_allowance = snap.searches_per_month if snap else None
    ceilings = [a for a in (env_allowance, plan_allowance) if a is not None]
    cycle_allowance = min(ceilings) if ceilings else None
    source = ("env+account" if env_allowance is not None and snap
              else "env_cycle" if env_allowance is not None else "account_api")

    cycle = billing_cycle(today,
                          renewal_date=snap.renewal_date if snap else None,
                          cycle_day=billing_cycle_day())
    if cycle.source == "trailing_31_days":
        notes.append("billing renewal date unknown: counting the trailing "
                     "31 days (conservative)")
    window_start = moment - ROLLING_WINDOW
    scan_from = min(cycle.start, window_start.date())
    cutover, cutover_info = load_cutover(repository, moment)
    # Without the Account API, the count verified at the cutover still bounds
    # the new key until its allowance renews.
    baseline = cutover is not None and snap is None and (
        today.isoformat() < cutover.renewal_date if cutover.renewal_date
        else cycle.start <= cutover.at.date())
    if baseline:
        scan_from = min(scan_from, cutover.at.date())
    entries = ledger_entries(repository, scan_from, window_start=window_start)
    if cutover is not None:
        old_key = [e for e in entries if cutover.excludes(e)]
        entries = [e for e in entries if not cutover.excludes(e)]
        cutover_info["excluded_requests"] = sum(e.requests for e in old_key)
        notes.append(f"SerpAPI key cutover at {cutover.at.isoformat()}: usage "
                     "finished before it is not counted")
    elif cutover_info is not None:
        notes.append("SerpAPI key cutover not applied: "
                     + cutover_info["not_applied_because"])
    daily = _by_day(entries)
    window = rolling_window(entries, moment, weekly)
    yesterday = today - timedelta(days=1)
    today_cats = dict(daily.get(today.isoformat(),
                                {c: 0 for c in CATEGORIES}))
    used_today_total = sum(today_cats.values())
    used_cycle_before = _sum_days(daily, cycle.start, yesterday)

    # Today's rows are always inside the window (started today, so stamped
    # after now - 168h), so the window room as a day total is room + today.
    rooms: dict[str, int] = {"daily_limit": cap,
                             "weekly_window": window.room + used_today_total}
    if cycle_allowance is not None:
        rooms["billing_cycle"] = cycle_allowance - used_cycle_before
    if snap is not None:
        # SerpAPI's own remaining count (successful searches only) restored
        # to the start of the day, minus the safety reserve.
        rooms["serpapi_remaining"] = (snap.searches_left + used_today_total
                                      - reserve())
        if cutover is not None:
            rooms["serpapi_remaining"] -= _not_yet_billed(entries,
                                                          snap.fetched_at)
    if baseline:
        used_since = sum(e.requests for e in entries
                         if e.day != today.isoformat())
        rooms["cutover_allowance"] = (cutover.searches_left - reserve()
                                      - used_since)
    # Ties resolve in this order, so the reported limit is stable.
    order = ("daily_limit", "weekly_window", "billing_cycle",
             "serpapi_remaining", "cutover_allowance")
    limiting = min(rooms, key=lambda k: (rooms[k], order.index(k)))
    total = max(0, rooms[limiting])
    alloc = allocate(total, w)
    pooled = moment.hour >= hour
    # Hard rolling-window bound at this instant (also covers rows that started
    # before today but finished today, which are in the window, not "today").
    free = max(0, min(total - used_today_total, window.room))
    if pooled:
        available = {c: free for c in CATEGORIES}
    else:
        available = {c: min(max(0, alloc[c] - today_cats[c]), free)
                     for c in CATEGORIES}
    return BudgetState(
        day=today.isoformat(), source=source,
        cycle_allowance=cycle_allowance, plan_allowance=plan_allowance,
        env_allowance=env_allowance,
        cycle_start=cycle.start.isoformat(),
        cycle_end=cycle.end.isoformat() if cycle.end else None,
        cycle_source=cycle.source,
        used_cycle=used_cycle_before + used_today_total,
        cycle_room_start_of_day=max(0, min(
            [rooms[k] for k in ("billing_cycle", "serpapi_remaining",
                                "cutover_allowance")
             if k in rooms] or [total])),
        weekly_allowance=weekly,
        used_rolling_168h=window.used,
        weekly_room_now=max(0, window.room),
        window_start=window.start.isoformat(),
        window_end=window.end.isoformat(),
        window_next_release_at=(window.next_release_at.isoformat()
                                if window.next_release_at else None),
        weekly_frees_at=(window.frees_at.isoformat()
                         if window.frees_at else None),
        unsettled_reservations=window.unsettled_reservations,
        unsettled_requests=window.unsettled_requests,
        oldest_unsettled_started_at=(
            window.oldest_unsettled_started_at.isoformat()
            if window.oldest_unsettled_started_at else None),
        blocked_until_settled=window.blocked_until_settled,
        daily_cap=cap, daily_total=total, weights=w, allocation=alloc,
        used_today=today_cats, release_hour=hour, pooled=pooled,
        available=available, limiting_factor=limiting,
        account=snap.to_dict() if snap else None, notes=notes,
        key_cutover=cutover_info)


def available_for(repository, category: str, *,
                  now: datetime | None = None) -> tuple[int, BudgetState]:
    if category not in CATEGORIES:
        raise BudgetConfigError(f"unknown budget category {category!r}")
    state = compute_state(repository, now=now)
    return state.available[category], state


# -- display summary (launcher + dashboard panels) ----------------------------

LIMIT_LABELS = {
    "daily_limit": "Daily limit",
    "weekly_window": "Rolling 168-hour limit",
    "billing_cycle": "Billing-cycle limit",
    "serpapi_remaining": "SerpAPI searches left",
    "cutover_allowance": "Allowance verified at the key cutover",
    "allowance_unknown": "Allowance unknown",
    "config_error": "Budget configuration error",
    "ledger_unverifiable": "Spend ledger cannot be verified",
}


def _utc_label(iso: str | None) -> str:
    """``2026-12-21 14:05 UTC`` for an ISO timestamp (display only)."""
    moment = parse_utc(iso)
    return moment.strftime("%Y-%m-%d %H:%M UTC") if moment else str(iso)


def _blocked_message(key: str, state: "BudgetState | None",
                     error: str | None = None) -> str:
    if key == "allowance_unknown":
        return ("SerpAPI allowance unknown: live searches are blocked. Set "
                "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET or make the SerpAPI "
                "Account API reachable.")
    if key in ("config_error", "ledger_unverifiable") or state is None:
        return f"Live searches are blocked: {error or key}."
    if key == "daily_limit":
        return (f"Daily limit of {state.daily_cap} reached; resets at "
                "00:00 UTC.")
    if key == "weekly_window":
        when = (f"the next search frees up at {_utc_label(state.weekly_frees_at)}"
                if state.weekly_frees_at
                else (f"{state.unsettled_reservations} unsettled "
                      f"reservation(s) holding {state.unsettled_requests} "
                      "searches stay counted until an administrator "
                      "settles them")
                if state.blocked_until_settled
                else "searches free up as older usage leaves the window")
        return (f"Rolling 168-hour limit of {state.weekly_allowance} reached "
                f"({state.used_rolling_168h} used since "
                f"{_utc_label(state.window_start)}); {when}.")
    if key == "billing_cycle":
        when = (f"on {state.cycle_end}" if state.cycle_end
                else "when the billing cycle renews")
        return (f"Billing-cycle limit of {state.cycle_allowance} reached; "
                f"resets {when}.")
    if key == "serpapi_remaining":
        left = (state.account or {}).get("searches_left")
        return (f"SerpAPI reports {left} searches left; the last "
                f"{reserve()} are held in reserve.")
    if key == "cutover_allowance":
        return ("The SerpAPI Account API is unavailable and the allowance "
                "verified at the key cutover is used up; the last "
                f"{reserve()} are held in reserve.")
    return f"Live searches are blocked ({key})."


def display_summary(repository, *, now: datetime | None = None,
                    account: Any = None) -> dict:
    """What the launcher and dashboard panels show. Never calls SerpAPI.

    Uses the cached Account API snapshot (``account`` overrides it). Every
    "remaining" figure here is the true remaining after ALL limits; when no
    search can start, ``blocked_by`` names the limit that prevents it.
    """
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    snap = account if account is not None else cached_account_snapshot()
    out: dict[str, Any] = {"day": moment.date().isoformat(),
                           "allowance_known": False}
    try:
        state = compute_state(repository, now=moment, account=snap,
                              use_account=False)
    except Exception as exc:
        from discovery.spend import AllowanceUnknown, SpendCapExceeded
        if isinstance(exc, AllowanceUnknown):
            key = "allowance_unknown"
        elif isinstance(exc, SpendCapExceeded):
            key = "ledger_unverifiable"
        elif isinstance(exc, BudgetConfigError):
            key = "config_error"
        else:
            raise
        out.update({"remaining_today": 0, "blocked_by": key,
                    "blocked_label": LIMIT_LABELS[key],
                    "blocked_message": _blocked_message(key, None, str(exc)),
                    "error": str(exc)})
        try:
            today = usage_by_day(repository, moment.date()).get(
                moment.date().isoformat(), {})
            out["daily"] = {"used": sum(today.values()), "limit": daily_cap()}
        except Exception:
            pass
        return out

    used_today = sum(state.used_today.values())
    free = max(0, state.daily_total - used_today)
    cycle_left = (max(0, state.cycle_allowance - state.used_cycle)
                  if state.cycle_allowance is not None else None)
    serp = None
    if state.account:
        serp = {"searches_left": state.account.get("searches_left"),
                "plan_allowance": state.account.get("searches_per_month"),
                "renewal_date": state.account.get("renewal_date"),
                "checked_at": state.account.get("fetched_at"),
                "reserve": reserve()}
    blocked = None if free > 0 else state.limiting_factor
    if free == 0 and used_today >= state.daily_cap:
        blocked = "daily_limit"
    category_blocked = []
    if free > 0 and not state.pooled:
        category_blocked = [c for c in CATEGORIES if state.available[c] <= 0]
    out.update({
        "allowance_known": True,
        "allowance_source": state.source,
        "daily": {"used": used_today, "limit": state.daily_cap,
                  "remaining": max(0, state.daily_cap - used_today)},
        # Exact rolling 168-hour window at this instant (the same figure the
        # reservation check uses), never calendar days.
        "weekly": {"used": state.used_rolling_168h,
                   "limit": state.weekly_allowance,
                   "remaining": state.weekly_room_now,
                   "window_hours": WINDOW_HOURS,
                   "window_start": state.window_start,
                   "window_end": state.window_end,
                   "next_release_at": state.window_next_release_at,
                   "frees_at": state.weekly_frees_at,
                   "unsettled_reservations": state.unsettled_reservations,
                   "unsettled_requests": state.unsettled_requests,
                   "oldest_unsettled_started_at":
                       state.oldest_unsettled_started_at,
                   "blocked_until_settled": state.blocked_until_settled},
        "cycle": {"used": state.used_cycle, "limit": state.cycle_allowance,
                  "remaining": cycle_left, "start": state.cycle_start,
                  "end": state.cycle_end, "source": state.cycle_source},
        "serpapi": serp,
        "today_total": state.daily_total,
        "remaining_today": free,
        "limiting_factor": state.limiting_factor,
        "limiting_label": LIMIT_LABELS[state.limiting_factor],
        "blocked_by": blocked,
        "blocked_label": LIMIT_LABELS[blocked] if blocked else None,
        "blocked_message": _blocked_message(blocked, state)
        if blocked else None,
        "available": dict(state.available),
        "pooled": state.pooled,
        "release_hour_utc": state.release_hour,
        "category_blocked": category_blocked,
        "notes": list(state.notes),
        "key_cutover": state.key_cutover,
    })
    return out


# -- usage report (admin) ------------------------------------------------------

def usage_report(repository, *, now: datetime | None = None,
                 check_account: bool = False) -> dict:
    """Admin view: budget state plus the attempt ledger. Never raises on an
    unknown allowance; reports it instead."""
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    report: dict[str, Any] = {"generated_at": moment.isoformat()}
    snap = account_snapshot() if check_account else cached_account_snapshot()
    since_day = moment.strftime("%Y-%m-01")
    try:
        state = compute_state(repository, now=moment, account=snap,
                              use_account=False)
        report["budget"] = state.to_dict()
        report["allowance_known"] = True
        since_day = state.cycle_start
    except Exception as exc:  # AllowanceUnknown or BudgetConfigError
        report["budget"] = None
        report["allowance_known"] = False
        report["error"] = str(exc)
    attempts = {}
    if hasattr(repository, "serpapi_usage_summary"):
        attempts = repository.serpapi_usage_summary(since_day=since_day)
    report["attempts"] = attempts
    if snap is not None and snap.this_month_usage is not None:
        ledger = report["budget"]["used_cycle"] if report.get("budget") else None
        report["drift"] = {
            "serpapi_this_cycle_usage": snap.this_month_usage,
            "mie_ledger_cycle": ledger,
            "difference": (ledger - snap.this_month_usage)
            if ledger is not None else None,
            "note": ("MIE counts every live attempt; SerpAPI bills only "
                     "successful searches, so MIE >= SerpAPI is expected."),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        description="Show the SerpAPI budget state (reads the ledger only).")
    parser.add_argument("--account", action="store_true",
                        help="also call the free SerpAPI Account API")
    parser.add_argument("--allow-postgres", action="store_true",
                        help="read MIE_PG_DSN instead of local SQLite")
    args = parser.parse_args(argv)
    from discovery.radio.reassess import open_local_storage
    storage = open_local_storage(allow_postgres=args.allow_postgres)
    print(json.dumps(usage_report(storage, check_account=args.account),
                     indent=2, default=str))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
