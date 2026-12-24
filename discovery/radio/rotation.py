"""Radio discovery query rotation (coverage matrix + least-recently-used).

A *cell* is one combination of genre x country x station type x broadcast
format x search intent. Each scheduled radio job searches exactly one cell,
so consecutive days never repeat identical queries, and coverage spreads
across genres, countries, station types, formats and intents.

Selection is deterministic:

1. cells used within ``MIE_RADIO_ROTATION_COOLDOWN_DAYS`` (default 30) are
   skipped (last use comes from the ``serpapi_usage`` ledger);
2. never-used cells come first, ordered by a stable hash of the cell key
   (an even spread instead of exhausting one genre/country first);
3. then the least recently used cells, oldest first.

A cell travels to the radio runner through the job envelope's reserved
``patterns`` lane as ``"rotation:<cell key>"``, so the public
``DiscoveryRequest`` contract and the API envelope do not change. Cells only
shape query text and geo-targeting; nothing here is ever stored as a fact
about a station (a genre searched for is never a genre the station plays).
"""

from __future__ import annotations

import hashlib
import itertools
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

ROTATION_PREFIX = "rotation:"
NONE = "-"

GENRES = (NONE, "hip hop", "r&b", "afrobeats", "rock", "indie", "jazz",
          "electronic", "country", "gospel", "reggae", "pop", "folk",
          "classical")
COUNTRIES = ("United States", "United Kingdom", "Canada", "Australia",
             "Ireland", "New Zealand", "Nigeria", "Ghana", "Kenya",
             "South Africa", "Germany", "Netherlands")
STATION_TYPES = ("community", "college", "independent", "public",
                 "internet")
FORMATS = (NONE, "new music", "local music", "specialist music show",
           "freeform")
INTENTS = ("music submissions", "submit music", "music director",
           "program director")

DEFAULT_COOLDOWN_DAYS = 30
DEFAULT_QUERIES_PER_CELL = 2


@dataclass(frozen=True)
class Cell:
    genre: str
    country: str
    station_type: str
    format: str
    intent: str

    @property
    def key(self) -> str:
        return "|".join((self.genre, self.country, self.station_type,
                         self.format, self.intent))

    def job_envelope(self, limit: int = 25) -> dict:
        """One radio job for this cell (shared DiscoveryRequest fields)."""
        job = {
            "organization_type": "radio",
            "query": f"{self.station_type} radio station",
            "station_type": self.station_type,
            "country": self.country,
            "limit": limit,
            "patterns": [ROTATION_PREFIX + self.key],
        }
        if self.genre != NONE:
            job["genre"] = self.genre
        return job


def all_cells() -> list[Cell]:
    return [Cell(*parts) for parts in itertools.product(
        GENRES, COUNTRIES, STATION_TYPES, FORMATS, INTENTS)]


def parse_cell(key: str) -> Cell | None:
    """A validated cell from its key, or None (unknown values rejected)."""
    parts = str(key or "").split("|")
    if len(parts) != 5:
        return None
    cell = Cell(*parts)
    if (cell.genre in GENRES and cell.country in COUNTRIES
            and cell.station_type in STATION_TYPES
            and cell.format in FORMATS and cell.intent in INTENTS):
        return cell
    return None


def cell_from_patterns(patterns) -> Cell | None:
    for item in patterns or ():
        if isinstance(item, str) and item.startswith(ROTATION_PREFIX):
            return parse_cell(item[len(ROTATION_PREFIX):])
    return None


def _env_int(name: str, default: int, lo: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(lo, int(raw))
    except ValueError:
        return default


def cooldown_days() -> int:
    return _env_int("MIE_RADIO_ROTATION_COOLDOWN_DAYS", DEFAULT_COOLDOWN_DAYS)


def queries_per_cell() -> int:
    return _env_int("MIE_RADIO_QUERIES_PER_CELL", DEFAULT_QUERIES_PER_CELL, 1)


def _stable(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


DEFAULT_JOBS_PER_ROTATION = 3
MAX_JOBS_PER_ROTATION = 10


def _in_flight_cells(storage, since_iso: str) -> dict[str, str]:
    """Cells of recent radio jobs (queued/running included) by start time.

    A planned cell counts as used as soon as its job is recorded, so two
    rotation calls on the same day never pick the same cell.
    """
    out: dict[str, str] = {}
    if not hasattr(storage, "list_discovery_jobs"):
        return out
    for row in storage.list_discovery_jobs(limit=500):
        started = str(row.get("started_at") or "")
        if started < since_iso:
            break
        if row.get("organization_type") not in ("radio", "station"):
            continue
        full = storage.get_discovery_job(row["run_id"]) or {}
        cell = cell_from_patterns((full.get("config") or {}).get("patterns"))
        if cell is not None and started > out.get(cell.key, ""):
            out[cell.key] = started
    return out


def plan_rotation(storage, count: int, *,
                  now: datetime | None = None) -> list[Cell]:
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    last_used = dict(storage.serpapi_cells_last_used()) \
        if hasattr(storage, "serpapi_cells_last_used") else {}
    since = (moment - timedelta(days=cooldown_days())).isoformat()
    for key, started in _in_flight_cells(storage, since).items():
        if started > last_used.get(key, ""):
            last_used[key] = started
    return next_cells(last_used, count, now=moment)


def submit_rotation(storage, submit, *, max_jobs: int | None = None,
                    now: datetime | None = None) -> dict:
    """Plan the next cells and submit one radio job per cell.

    ``submit`` is the existing scheduler's ``submit`` (it reserves the radio
    budget and raises ``SpendCapExceeded`` when the allocation is spent).
    Submission stops at the first refusal; nothing is retried here.
    """
    import uuid
    from discovery.jobs import prepare_discovery_job
    from discovery.models import utc_now_iso
    from discovery.spend import SpendCapExceeded
    if max_jobs is None:
        max_jobs = _env_int("MIE_RADIO_ROTATION_JOBS",
                            DEFAULT_JOBS_PER_ROTATION, 1)
    max_jobs = max(1, min(int(max_jobs), MAX_JOBS_PER_ROTATION))
    cells = plan_rotation(storage, max_jobs, now=now)
    want = queries_per_cell() + 1   # one retry of headroom
    submitted: list[dict] = []
    refused: str | None = None
    for cell in cells:
        org_type, config = prepare_discovery_job(cell.job_envelope())
        run_id = "job_" + uuid.uuid4().hex[:24]
        try:
            submit(run_id, org_type, config, utc_now_iso(), want=want)
        except SpendCapExceeded as exc:
            refused = str(exc)
            break
        submitted.append({"run_id": run_id, "cell": cell.key,
                          "status": "queued"})
    return {"submitted": submitted, "planned": [c.key for c in cells],
            "refused": refused, "requests_per_job": want}


def next_cells(last_used: dict[str, str], count: int, *,
               now: datetime | None = None) -> list[Cell]:
    """The next ``count`` cells to search (deterministic)."""
    if count <= 0:
        return []
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = (moment - timedelta(days=cooldown_days())).isoformat()
    fresh: list[Cell] = []
    stale: list[tuple[str, Cell]] = []
    for cell in all_cells():
        last = last_used.get(cell.key)
        if last is None:
            fresh.append(cell)
        elif last < cutoff:
            stale.append((last, cell))
    fresh.sort(key=lambda c: _stable(c.key))
    stale.sort(key=lambda pair: (pair[0], _stable(pair[1].key)))
    ordered = fresh + [c for _, c in stale]
    return ordered[:count]
