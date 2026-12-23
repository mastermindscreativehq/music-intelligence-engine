"""Radio-station discovery through SerpAPI's Google organic search.

Organization-type twin of ``discovery.djs.serpapi_provider``. The SerpAPI
wire format, response parsing, dedup-by-URL, and the hard no-fabrication
rules live in ONE place (``SerpApiSearchDjsProvider``); this module reuses
them verbatim and overrides only:

* the honest labels/messages, so station runs never claim to be DJ runs;
* ``_geo_params`` -- real SerpAPI geo-targeting (gl/hl/location) for the
  countries in the radio rotation matrix, not only the US;
* ``search`` -- an optional *metered* wrapper (active only when a
  ``usage_sink`` storage is attached) that serves fresh results from the
  query cache at zero cost and records every live attempt in the
  ``serpapi_usage`` ledger. Transport, retry and parsing are untouched.

Authentication is identical and credential-gated: ``SERPAPI_API_KEY`` (and
optionally ``SERPAPI_BASE_URL``). When unset, ``configured == False`` and
``search()`` raises ``DiscoveryProviderNotConfigured``.

The API key travels only as the ``api_key`` query parameter; it is never
logged, never part of a cache key, and never stored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from urllib.parse import parse_qs, urlsplit

from discovery.djs.serpapi_provider import (
    DEFAULT_BASE_URL,
    SERPAPI_API_KEY_ENV,
    SERPAPI_BASE_URL_ENV,
    SerpApiSearchDjsProvider,
)
from discovery.models import Candidate, DiscoveryRequest

logger = logging.getLogger("mie.discovery.radio.serpapi")

RADIO_PROVIDER_USER_AGENT = (
    "MusicIntelligenceEngine/0.5 (+independent station discovery)")

DEFAULT_CACHE_TTL_DAYS = 30

# country (lower-case aliases) -> (gl, hl, location label). Only countries
# listed here are geo-targeted; anything else is searched untargeted, exactly
# as before.
GEO_TARGETS: dict[str, tuple[str, str, str]] = {}
for _aliases, _gl, _hl, _label in (
    (("us", "usa", "united states", "united states of america"),
     "us", "en", "United States"),
    (("uk", "gb", "united kingdom", "great britain", "england"),
     "uk", "en", "United Kingdom"),
    (("ca", "canada"), "ca", "en", "Canada"),
    (("au", "australia"), "au", "en", "Australia"),
    (("ie", "ireland"), "ie", "en", "Ireland"),
    (("nz", "new zealand"), "nz", "en", "New Zealand"),
    (("ng", "nigeria"), "ng", "en", "Nigeria"),
    (("gh", "ghana"), "gh", "en", "Ghana"),
    (("ke", "kenya"), "ke", "en", "Kenya"),
    (("za", "south africa"), "za", "en", "South Africa"),
    (("de", "germany"), "de", "de", "Germany"),
    (("nl", "netherlands"), "nl", "nl", "Netherlands"),
):
    for _alias in _aliases:
        GEO_TARGETS[_alias] = (_gl, _hl, _label)

__all__ = [
    "DEFAULT_BASE_URL",
    "SERPAPI_API_KEY_ENV",
    "SERPAPI_BASE_URL_ENV",
    "RADIO_PROVIDER_USER_AGENT",
    "GEO_TARGETS",
    "SerpApiSearchRadioProvider",
    "cache_key_for",
    "load_serpapi_search_entries",
]


def _cache_ttl_days() -> int:
    raw = os.environ.get("MIE_SERPAPI_CACHE_TTL_DAYS", "").strip()
    if not raw:
        return DEFAULT_CACHE_TTL_DAYS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_CACHE_TTL_DAYS


def _cache_params(query: str, geo: dict) -> dict:
    """The cache identity of one search: never contains the API key."""
    params = {"engine": "google", "q": " ".join(str(query).lower().split())}
    for key in ("gl", "hl", "location"):
        if geo.get(key):
            params[key] = geo[key]
    return params


def cache_key_for(query: str, geo: dict) -> str:
    blob = json.dumps(_cache_params(query, geo), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _query_hash(query: str) -> str:
    norm = " ".join(str(query).lower().split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


class _MeteredFetcher:
    """Wraps the provider's fetcher for one search() call.

    Records each LIVE attempt (retries included) and stores successful
    organic results in the cache. It never changes what the provider sees.
    """

    def __init__(self, inner, provider: "SerpApiSearchRadioProvider",
                 geo: dict) -> None:
        self._inner = inner
        self._p = provider
        self._geo = geo
        self._attempts: dict[str, int] = {}

    def __getattr__(self, name):  # delegate anything else
        return getattr(self._inner, name)

    def fetch(self, url, timeout=None):
        query = (parse_qs(urlsplit(url).query).get("q") or [""])[0]
        attempt = self._attempts.get(query, 0)
        self._attempts[query] = attempt + 1
        try:
            result = self._inner.fetch(url, timeout=timeout)
        except Exception as exc:
            self._p._record(query, "live_error" if attempt == 0 else "retry",
                            attempt=attempt, error_kind=type(exc).__name__)
            raise
        ok = bool(getattr(result, "ok", False))
        organic = None
        error_payload = False
        if ok and getattr(result, "body", None):
            try:
                payload = json.loads(result.body)
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, dict):
                if payload.get("error"):
                    error_payload = True
                elif isinstance(payload.get("organic_results"), list):
                    organic = payload["organic_results"]
        if ok and not error_payload:
            self._p._record(query, "live_ok", attempt=attempt,
                            http_status=getattr(result, "status", None))
            if organic is not None:
                self._p._store_cache(query, self._geo, organic)
        else:
            self._p._record(
                query, "live_error" if attempt == 0 else "retry",
                attempt=attempt, http_status=getattr(result, "status", None),
                error_kind=("provider_error" if error_payload
                            else getattr(result, "error_kind", None)))
        return result


class SerpApiSearchRadioProvider(SerpApiSearchDjsProvider):
    """REAL public-web station discovery through SerpAPI Google search.

    Same transport and parsing as the DJ provider; only the provider label,
    messages, geo-targeting and the optional metering differ. Candidates
    carry honest provenance (``source = serpapi_google``) and geography ONLY
    when the organic result actually contained it.
    """

    provider_label = "radio_station"
    default_user_agent = RADIO_PROVIDER_USER_AGENT

    # Metering (set by the radio job). None keeps plain DJ-identical search.
    usage_sink: Any = None
    run_id: str | None = None
    rotation_cell: str | None = None
    cache_hits: int = 0

    def _not_configured_message(self) -> str:
        return (
            "radio station discovery provider is not configured: set "
            f"{SERPAPI_API_KEY_ENV} (and optionally {SERPAPI_BASE_URL_ENV})"
            " in .env — see .env.example")

    def _unreachable_message(self) -> str:
        return (
            "radio station discovery provider is not configured: SerpAPI is "
            "not reachable from this host (no real discovery was "
            "performed and nothing was fabricated).")

    def _geo_params(self, request: DiscoveryRequest) -> dict:
        target = GEO_TARGETS.get((request.country or "").strip().lower())
        if target is None:
            return {}
        gl, hl, label = target
        loc_parts = [p for p in (request.city, request.state_or_region, label)
                     if p]
        return {"gl": gl, "hl": hl, "location": ", ".join(loc_parts)}

    # -- metering --------------------------------------------------------------

    def _record(self, query: str, outcome: str, *, attempt: int = 0,
                http_status: int | None = None,
                error_kind: str | None = None) -> None:
        sink = self.usage_sink
        if sink is None or not hasattr(sink, "record_serpapi_usage"):
            return
        now = datetime.now(timezone.utc)
        try:
            sink.record_serpapi_usage({
                "usage_id": "use_" + uuid.uuid4().hex[:24],
                "occurred_at": now.isoformat(),
                "day": now.strftime("%Y-%m-%d"),
                "category": "radio",
                "run_id": self.run_id,
                "query_hash": _query_hash(query),
                "rotation_cell": self.rotation_cell,
                "attempt": attempt,
                "outcome": outcome,
                "http_status": http_status,
                "error_kind": error_kind,
            })
        except Exception:  # the ledger must never break discovery
            logger.exception("serpapi usage ledger write failed")

    def _store_cache(self, query: str, geo: dict, organic: list) -> None:
        sink = self.usage_sink
        ttl = _cache_ttl_days()
        if ttl <= 0 or sink is None or not hasattr(sink, "put_serpapi_cache"):
            return
        now = datetime.now(timezone.utc)
        # Keep only the fields the candidate parser reads.
        slim = [{k: e.get(k) for k in ("title", "link", "url", "snippet")
                 if isinstance(e, dict) and e.get(k) is not None}
                for e in organic if isinstance(e, dict)]
        try:
            sink.put_serpapi_cache({
                "cache_key": cache_key_for(query, geo),
                "query": " ".join(str(query).split()),
                "params": _cache_params(query, geo),
                "results": slim,
                "fetched_at": now.isoformat(),
                "expires_at": (now + timedelta(days=ttl)).isoformat(),
            })
        except Exception:
            logger.exception("serpapi cache write failed")

    def _cached(self, query: str, geo: dict) -> list | None:
        sink = self.usage_sink
        if _cache_ttl_days() <= 0 or sink is None \
                or not hasattr(sink, "get_serpapi_cache"):
            return None
        try:
            hit = sink.get_serpapi_cache(
                cache_key_for(query, geo),
                datetime.now(timezone.utc).isoformat())
        except Exception:
            logger.exception("serpapi cache read failed")
            return None
        if not hit or not isinstance(hit.get("results"), list):
            return None
        return hit["results"]

    def search(self, request: DiscoveryRequest, queries: Sequence[str],
               **kwargs) -> list[Candidate]:
        if self.usage_sink is None or not self.configured:
            return super().search(request, queries, **kwargs)
        geo = self._geo_params(request)
        self.cache_hits = 0
        cached: list[Candidate] = []
        seen: set[str] = set()
        live: list[str] = []
        for query in queries:
            results = self._cached(query, geo)
            if results is None:
                live.append(query)
                continue
            self.cache_hits += 1
            self._record(query, "cache_hit")
            for entry in results:
                candidate = self._candidate_from_result(entry, request, query)
                if candidate is not None and candidate.url not in seen:
                    seen.add(candidate.url)
                    cached.append(candidate)
        out = list(cached)
        if live and len(out) < request.limit:
            inner = self._fetcher
            self._fetcher = _MeteredFetcher(inner, self, geo)
            try:
                fresh = super().search(request, live, **kwargs)
            finally:
                self._fetcher = inner
            for candidate in fresh:
                if candidate.url not in seen:
                    seen.add(candidate.url)
                    out.append(candidate)
        else:
            self.requests_issued = 0
            self.failures = []
        return out[:request.limit]


def load_serpapi_search_entries(
    base_url: str | None = None,
    api_key: str | None = None,
    *,
    fetcher=None,
) -> SerpApiSearchRadioProvider:
    """Provider factory honouring env overrides; cron-usable."""
    return SerpApiSearchRadioProvider(
        base_url=base_url, api_key=api_key, fetcher=fetcher)
