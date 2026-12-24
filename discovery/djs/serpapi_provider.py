"""Dedicated DJ discovery through SerpAPI's Google organic search.

The generic ``discovery.djs.http_provider.HttpSearchSearchDjsProvider`` maps
a provider that answers ``Authorization: Bearer`` with a ``{"results": ...}``
body. SerpAPI authenticates instead through the ``api_key`` QUERY parameter
and returns Google organic hits under the ``organic_results`` key — feeding
the generic provider a SerpAPI response silently yields zero candidates
(payload has no ``results`` list). This module is the honest SerpAPI twin:
it emits the same ``Candidate`` contract the DJ engine consumes, speaks
SerpAPI's actual wire format (``engine=google&q=...&api_key=...``), records
honest provenance (``source = serpapi_google``), and NEVER fabricates a
result, a contact channel, or geography that the live response did not
actually carry.

Authentication (live, credential-gated)
---------------------------------------
Reads, in order:

1. explicit ``base_url``/``api_key`` arguments (tests / process wiring), or
2. environment variables ``SERPAPI_BASE_URL`` and ``SERPAPI_API_KEY``
   (production, documented in ``.env.example``).

When no SerpAPI key is configured the provider reports ``configured ==
False`` and ``search()`` raises ``DiscoveryProviderNotConfigured``. The
application MUST then answer the honest "DJ discovery provider is not
configured" response — it must NEVER fabricate live discovery results
(nothing is ever seeded from the deterministic seed list, which remains a
TEST-ONLY building block, never a stand-in for real discovery).

The API key travels only as the ``api_key`` query parameter of the outbound
request URL. It is never written into logs, exception messages, responses,
candidate fields, or any other output.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any, Sequence
from urllib.parse import urlencode, urlsplit

from discovery.models import (
    Candidate,
    DiscoveryRequest,
    Failure,
    SourceType,
)
from discovery.djs.http_provider import DiscoveryProviderNotConfigured
from discovery.spend import SEARCH_REQUESTS_PER_RUN, SEARCH_RETRIES_PER_QUERY

logger = logging.getLogger("mie.discovery.djs.serpapi")

SERPAPI_BASE_URL_ENV = "SERPAPI_BASE_URL"
SERPAPI_API_KEY_ENV = "SERPAPI_API_KEY"
DEFAULT_BASE_URL = "https://serpapi.com/search"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_USER_AGENT = "MusicIntelligenceEngine/0.5 (+independent DJ discovery)"

RETRYABLE_ERROR_KINDS = {"http_status", "connection_error", "timeout", "dns_error", "ssl_error", "transport_exception", "provider_error"}
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
DEFAULT_MAX_RETRIES = SEARCH_RETRIES_PER_QUERY  # approved: 1 retry per query
DEFAULT_RETRY_BASE_DELAY = 0.5
DEFAULT_RETRY_MAX_DELAY = 30.0


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def _clean_title(entry: Any, url: str) -> str:
    title = " ".join(str(entry or url).split())
    return title or url


def _clean_geo(value: Any) -> str | None:
    return _clean(value)


class SerpApiSearchDjsProvider:
    """REAL public-web DJ discovery through SerpAPI's Google search engine.

    ``search()`` issues one HTTP request per query against
    ``{base_url}?engine=google&q=<query>&api_key=<key>`` via the injected
    ``fetcher`` (the same seam the radio/DJ engine uses — an HTTP client
    exposing ``fetch(url, *, timeout=None) -> FetchResult``). SerpAPI's
    ``organic_results`` array is parsed; each organic result is mapped to a
    ``Candidate`` whose provenance records the live source (``source =
    serpapi_google``), whose snippet is carried only when present, and whose
    geography is carried ONLY when the organic result actually contains it —
    it is never derived from the query or the request, and never fabricated.

    The wire format lives here once. Organization-type twins (e.g.
    ``discovery.radio.serpapi_provider.SerpApiSearchRadioProvider``) subclass
    this and override ONLY the honest labels/messages below — never the
    transport, parsing, or no-fabrication rules.
    """

    # Overridable honest labels for twin org types (kept DJ-default here so
    # existing DJ behavior and messages are byte-for-byte unchanged).
    provider_label = "DJ"
    default_user_agent = DEFAULT_USER_AGENT

    # Spend control. ``request_budget`` caps search requests (retries included)
    # for one search() call; None uses SEARCH_REQUESTS_PER_RUN. ``requests_issued``
    # is the count actually made by the last search() call.
    request_budget: int | None = None
    requests_issued: int = 0

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        fetcher=None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        resolved = base_url if base_url is not None else (
            os.environ.get(SERPAPI_BASE_URL_ENV) or DEFAULT_BASE_URL)
        self.base_url = resolved.strip()
        self._api_key = api_key or os.environ.get(SERPAPI_API_KEY_ENV) or ""
        self.timeout = timeout
        if fetcher is None:
            from crawler.http import StdlibHttpFetcher
            fetcher = StdlibHttpFetcher(
                timeout_seconds=timeout, max_bytes=1_500_000,
                user_agent=self.default_user_agent, respect_robots=False,
                allowed_content_types=("application/json",),
            )
        self._fetcher = fetcher
        self._host = self._derive_host()
        self.failures: list[Failure] = []

    def _not_configured_message(self) -> str:
        return (
            "DJ discovery provider is not configured: set "
            f"{SERPAPI_API_KEY_ENV} (and optionally {SERPAPI_BASE_URL_ENV})"
            " in .env — see .env.example")

    def _unreachable_message(self) -> str:
        return (
            "DJ discovery provider is not configured: SerpAPI is "
            "not reachable from this host (no real discovery was "
            "performed and nothing was fabricated).")

    @property
    def configured(self) -> bool:
        """Live SerpAPI discovery requires BOTH a base URL and an API key."""
        return bool(self.base_url) and bool(self._api_key)

    def _derive_host(self) -> str:
        try:
            return urlsplit(self.base_url).netloc or "serpapi"
        except ValueError:
            return "serpapi"

    def _query_failure(self, query: str, error_kind: str, detail: str
                       ) -> Failure:
        message = f"serpapi query failed: {query}"
        if detail:
            message = f"{message}: {detail}"
        if self._api_key:
            message = message.replace(self._api_key, "[redacted]")
        return Failure(
            stage="provider", error_kind=error_kind, message=message)

    def _candidate_from_result(self, entry: dict, request: DiscoveryRequest,
                               query: str) -> Candidate | None:
        if not isinstance(entry, dict):
            return None
        url = str(entry.get("link") or entry.get("url") or "").strip()
        if not url:
            return None
        source = "serpapi_google"
        return Candidate(
            title=_clean_title(entry.get("title"), url),
            url=url,
            snippet=_clean(entry.get("snippet")) or "",
            source=source,
            source_type=SourceType.SEARCH_SOURCE,
            country=_clean_geo(entry.get("country")),
            state_or_region=_clean_geo(entry.get("state_or_region")),
            city=_clean_geo(entry.get("city")),
        )

    def _is_retryable(self, result) -> tuple[bool, int | None]:
        error_kind = getattr(result, "error_kind", None)
        status = getattr(result, "status", None)
        if error_kind == "http_status" and status in RETRYABLE_STATUS_CODES:
            return True, status
        if error_kind in {"connection_error", "timeout", "dns_error", "ssl_error"}:
            return True, status
        return False, status

    def _get_retry_after(self, result) -> float | None:
        # Try to extract Retry-After from response headers if present
        headers = getattr(result, "headers", None)
        if not headers:
            return None
        try:
            if isinstance(headers, dict):
                ra = headers.get("Retry-After") or headers.get("retry-after")
            else:
                ra = headers.get("Retry-After") or headers.get("retry-after") if hasattr(headers, "get") else None
            if ra:
                # Try seconds first
                try:
                    return float(str(ra).strip())
                except Exception:
                    pass
        except Exception:
            pass
        return None

    def _geo_params(self, request: DiscoveryRequest) -> dict:
        """SerpAPI geo-targeting parameters for one request.

        Unchanged DJ behaviour: only US requests are geo-targeted. Twin
        providers may override this hook (the radio provider adds more
        countries) without touching transport or parsing.
        """
        country_norm = (request.country or "").strip().lower()
        if country_norm in {"us", "usa", "united states", "united states of america"}:
            loc_parts = [p for p in (request.city, request.state_or_region, "United States") if p]
            return {"gl": "us", "hl": "en", "location": ", ".join(loc_parts)}
        return {}

    def search(
        self, request: DiscoveryRequest, queries: Sequence[str],
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY,
        retry_max_delay: float = DEFAULT_RETRY_MAX_DELAY,
    ) -> list[Candidate]:
        if not self.configured:
            raise DiscoveryProviderNotConfigured(self._not_configured_message())

        out: list[Candidate] = []
        seen_urls: set[str] = set()
        self.failures = []
        seen_queries: set[str] = set()
        budget = (self.request_budget if self.request_budget is not None
                  else SEARCH_REQUESTS_PER_RUN)
        self.requests_issued = 0
        budget_spent = False
        for query in queries:
            if len(out) >= request.limit:
                break
            norm_q = str(query).strip().lower()
            if norm_q in seen_queries:
                continue  # deduplicate identical queries
            seen_queries.add(norm_q)
            params = {"engine": "google", "q": query,
                      "api_key": self._api_key}
            params.update(self._geo_params(request))
            sep = "&" if "?" in self.base_url else "?"
            url = f"{self.base_url}{sep}{urlencode(params)}"
            attempt = 0
            result = None
            while attempt <= max_retries:
                # Every attempt, including a retry, is a paid request.
                if self.requests_issued >= budget:
                    self.failures.append(self._query_failure(
                        query, "budget_exhausted",
                        f"search budget of {budget} requests reached for "
                        "this run; query not sent"))
                    budget_spent = True
                    break
                self.requests_issued += 1
                try:
                    result = self._fetcher.fetch(url, timeout=self.timeout)
                except Exception as exc:
                    if attempt < max_retries:
                        delay = min(retry_max_delay, retry_base_delay * (2 ** attempt) + random.uniform(0, 0.1))
                        time.sleep(delay)
                        attempt += 1
                        continue
                    failure = self._query_failure(
                        query, "provider_error",
                        f"{type(exc).__name__}: {exc}")
                    logger.warning(
                        "serpapi_google transport failure: %s; "
                        "continuing with remaining queries.", failure.message)
                    self.failures.append(failure)
                    break
                if getattr(result, "ok", False):
                    break  # success
                retryable, status = self._is_retryable(result)
                if retryable and attempt < max_retries:
                    retry_after = self._get_retry_after(result)
                    if retry_after and retry_after > 0:
                        delay = min(retry_max_delay, max(retry_after, retry_base_delay * (2 ** attempt)))
                    else:
                        delay = min(retry_max_delay, retry_base_delay * (2 ** attempt) + random.uniform(0, 0.1))
                    logger.debug("serpapi_google retrying query=%s attempt=%s status=%s delay=%.2f", query, attempt + 1, status, delay)
                    time.sleep(delay)
                    attempt += 1
                    continue
                # Not retryable or out of retries
                failure = self._query_failure(
                    query,
                    getattr(result, "error_kind", None) or "provider_error",
                    getattr(result, "error_message", None) or (f"HTTP {status}" if status else ""))
                logger.warning(
                    "serpapi_google transport failure: %s; "
                    "continuing with remaining queries.", failure.message)
                self.failures.append(failure)
                result = None
                break
            if budget_spent:
                break
            if result is None or not getattr(result, "ok", False):
                continue
            if not getattr(result, "body", None):
                continue
            try:
                payload = json.loads(result.body)
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            # SerpAPI reports provider errors as a JSON body, e.g.
            # ``{"error": "..."}`` (often HTTP 200 with an error payload)
            if payload.get("error"):
                failure = self._query_failure(
                    query, "provider_error",
                    _clean(str(payload["error"])) or "serpapi returned an error")
                logger.warning(
                    "serpapi_google error payload: %s; continuing with "
                    "remaining queries.", failure.message)
                self.failures.append(failure)
                continue
            entries = payload.get("organic_results")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if len(out) >= request.limit:
                    break
                candidate = self._candidate_from_result(
                    entry, request, query)
                if candidate is None:
                    continue
                if candidate.url in seen_urls:
                    continue
                seen_urls.add(candidate.url)
                out.append(candidate)
        return out


def load_serpapi_search_entries(
    base_url: str | None = None, api_key: str | None = None, *,
    fetcher=None,
) -> SerpApiSearchDjsProvider:
    """Provider factory honouring env overrides; cron-usable."""
    return SerpApiSearchDjsProvider(
        base_url=base_url, api_key=api_key, fetcher=fetcher)
