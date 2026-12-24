"""Automation-facing DJ discovery job (Phase 11).

Thin adapter that reuses EVERY existing DJ discovery building block —
provider selector, ``DjsDiscoveryEngine``, the deterministic query builder,
and ``ingest_dj_discovery`` — so the automation path and the interactive
path stay one code path. Only DJ-specific wiring lives here; the generic
envelope validation / run ledger lives in ``discovery.jobs``.

Secrets stay where they live today: the SerpAPI key travels only inside the
provider's outbound query string and is never written to a report, a log
line, or a stored ``config``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from discovery.djs.http_provider import DiscoveryProviderNotConfigured
from discovery.djs.pipeline import DjsDiscoveryEngine
from discovery.djs.selector import select_djs_discovery_provider
from discovery.models import DiscoveryRequest
from discovery.spend import requests_issued

from djs.service import ingest_dj_discovery


def _provider_label(provider: Any) -> str:
    """Honest, side-effect-free provider label for the run ledger."""
    cls = type(provider).__name__
    if cls == "SerpApiSearchDjsProvider":
        return "serpapi_google"
    if cls == "HttpSearchDjsProvider":
        host = getattr(provider, "_host", None)
        return f"djs_http_search:{host}" if host else "http_search"
    return cls or "unknown"


@dataclass
class SyncDiscoverRun:
    """Ledger handle for one synchronous discover call (see begin/finish)."""

    run_id: str
    started_at: str
    budget: int
    config: dict


def begin_sync_discover(repository, provider, request) -> SyncDiscoverRun:
    """Reserve search budget and record the call as running, before any search.

    Raises :class:`discovery.spend.SpendCapExceeded` (no provider call made)
    when today's budget is spent. The provider is capped to the reservation.
    """
    from discovery import spend
    from discovery.models import utc_now_iso
    started = utc_now_iso()
    config = request.to_dict()
    with spend.ledger_guard(repository):
        budget = spend.reserve_budget(repository, category="dj")
        run_id = spend.open_sync_run(repository, budget, config, started)
    provider.request_budget = budget
    return SyncDiscoverRun(run_id=run_id, started_at=started,
                           budget=budget, config=config)


def finish_sync_discover(repository, run: SyncDiscoverRun, provider, *,
                         status: str, error: str | None = None,
                         candidates: int = 0, ingested: int = 0,
                         duplicates: int = 0, failures: int = 0) -> None:
    """Replace the reservation with the requests actually issued.

    A ``failed`` call never releases its reservation: it keeps the larger of
    the reservation and the requests issued.
    """
    from discovery import spend
    from discovery.models import utc_now_iso
    queries = spend.requests_issued(provider, default=run.budget)
    if status == "failed":
        queries = max(queries, int(run.budget))
    repository.record_discovery_job(spend.sync_report(
        run_id=run.run_id, started_at=run.started_at, config=run.config,
        status=status, provider=spend.provider_label(provider),
        queries_run=queries,
        completed_at=utc_now_iso(), error=error, candidates=candidates,
        ingested=ingested, duplicates=duplicates, failures=failures))


def run_dj_discovery_job(repository, config: dict, *, fetcher: Any = None,
                         request_budget: int | None = None) -> dict:
    """Execute one DJ discovery job; returns the run counters.

    ``config`` holds ONLY the shared ``DiscoveryRequest`` fields (the
    dispatcher strips the ``organization_type``/``patterns`` envelope). When
    no live provider is configured the honest
    :class:`DiscoveryProviderNotConfigured` is raised — nothing is ever
    fabricated and nothing is ingested. ``request_budget`` caps the search
    requests this run may issue (retries included); ``queries_run`` reports
    the requests actually issued.
    """
    provider = select_djs_discovery_provider(fetcher=fetcher)
    if not provider.configured:
        raise DiscoveryProviderNotConfigured(
            "DJ discovery provider is not configured: set SERPAPI_API_KEY "
            "(or DJS_SEARCH_BASE_URL / DJS_SEARCH_API_KEY) in .env — see "
            ".env.example")
    if request_budget is not None:
        provider.request_budget = request_budget

    request = DiscoveryRequest.from_dict(config)
    engine = DjsDiscoveryEngine(provider, fetcher=fetcher)
    try:
        result = engine.run(request)
        ingest = ingest_dj_discovery(repository, result.records)
    except Exception as exc:
        # Accounting only: searches already issued stay counted when the
        # run fails afterwards (e.g. the database write).
        from discovery.spend import note_requests_used
        note_requests_used(exc, provider)
        raise
    return {
        "provider": _provider_label(provider),
        "queries_run": requests_issued(provider, default=len(result.queries)),
        "candidates_found": len(result.records),
        "records_ingested": ingest["created"] + ingest["merged"],
        "duplicates": ingest["duplicates_removed"] + ingest["merged"],
        "failures": len(result.failures) + len(ingest["failures"]),
    }