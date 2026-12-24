"""Automation-facing station discovery job.

Thin adapter that reuses EVERY existing station building block — the
deterministic provider selector, ``RadioDiscoveryEngine`` (Phase 2),
``EnrichmentEngine`` (Phase 3), the deterministic query builder, and
``ingest_station_discovery`` — so the automation path and the interactive
path stay one code path. Only radio wiring lives here; the generic envelope
validation / run ledger lives in ``discovery.jobs``.

Flow: provider -> RadioDiscoveryEngine -> (post-fetch hard gate: only
records the site evidence does NOT reject proceed) -> EnrichmentEngine ->
ingest (``repository.ingest_intelligence``). The enrichment stage turns
discovered station records into IntelligenceRecords carrying useful-page,
submission, contact and fetch provenance — plus an evidence-backed
``outreach_readiness`` projection — before the single existing persistence
path stores them. The hard gate is verdict =/= rejected: ``rejected``
records are reported and never persisted, while ``qualified`` AND
``needs_review`` records are enriched, readiness-marked (outreach_ready /
needs_review + reason), and persisted. ``needs_review`` rows remain hidden
from normal listings by the existing quarantine read filter yet stay
reviewable — they are never silently treated as outreach-ready.

Secrets stay where they live today: the SerpAPI key travels only inside the
provider's outbound query string and is never written to a report, a log
line, or a stored ``config``.
"""

from __future__ import annotations

from typing import Any

from discovery.djs.http_provider import DiscoveryProviderNotConfigured
from discovery.models import DiscoveryRequest
from discovery.spend import note_requests_used, requests_issued
from discovery.radio.enrich_pipeline import EnrichmentEngine
from discovery.radio.pipeline import RadioDiscoveryEngine
from discovery.radio.qualify import QUALIFIED, REJECTED
from discovery.radio.queries import build_cell_queries
from discovery.radio.rotation import cell_from_patterns, queries_per_cell
from discovery.radio.selector import select_radio_discovery_provider

from stations.service import ingest_station_discovery


def _provider_label(provider: Any) -> str:
    """Honest, side-effect-free provider label for the run ledger."""
    cls = type(provider).__name__
    if cls in ("SerpApiSearchRadioProvider", "SerpApiSearchDjsProvider"):
        return "serpapi_google"
    return cls or "unknown"


def _build_enrichment(fetcher: Any) -> EnrichmentEngine:
    """Share an injected fetcher (tests/offline); go live in production."""
    if fetcher is not None:
        return EnrichmentEngine(fetcher=fetcher)
    engine = EnrichmentEngine()
    engine.set_live()
    return engine


def run_radio_discovery_job(repository, config: dict, *,
                            fetcher: Any = None,
                            request_budget: int | None = None) -> dict:
    """Execute one station discovery job; returns the run counters.

    ``config`` holds ONLY the shared ``DiscoveryRequest`` fields (the
    dispatcher strips the ``organization_type``/``patterns`` envelope). When
    no live provider is configured the honest
    :class:`DiscoveryProviderNotConfigured` is raised — nothing is ever
    fabricated and nothing is ingested.
    """
    provider = select_radio_discovery_provider(fetcher=fetcher)
    if not provider.configured:
        raise DiscoveryProviderNotConfigured(
            "station discovery provider is not configured: set "
            "SERPAPI_API_KEY (and optionally SERPAPI_BASE_URL) in .env — "
            "see .env.example")
    if request_budget is not None:
        provider.request_budget = request_budget
    try:
        return _run_with_provider(repository, provider, config, fetcher)
    except Exception as exc:
        # Searches already issued stay counted even when enrichment,
        # processing or the database write fails afterwards.
        note_requests_used(exc, provider)
        raise


def _run_with_provider(repository, provider, config: dict,
                       fetcher: Any) -> dict:
    # The reserved ``patterns`` lane may carry one rotation cell
    # ("rotation:<cell key>"); it shapes query wording only and is never a
    # fact about any station. Unknown pattern values are ignored.
    config = dict(config)
    cell = cell_from_patterns(config.pop("patterns", None))
    request = DiscoveryRequest.from_dict(config)
    # Metering: cache hits cost nothing; every live attempt is recorded.
    if hasattr(repository, "record_serpapi_usage"):
        provider.usage_sink = repository
        provider.rotation_cell = cell.key if cell else None
    engine = RadioDiscoveryEngine(provider, fetcher=fetcher)
    if cell is not None:
        # Rotation jobs: cell-specific wording, and freshly assessed domains
        # are not re-fetched. Manual/admin jobs keep the existing behaviour.
        engine.query_override = build_cell_queries(
            request, cell, queries_per_cell())
        engine.skip_domains = _fresh_known_domains(repository)
    discovery = engine.run(request)

    # The post-fetch hard gate decides what is stored: only records whose
    # site carried verifiable station evidence reach enrichment + ingest.
    # "verified" here means the record is NOT rejected — a needs_review
    # record still has evidence to review (its readiness projection carries
    # the reason) and must be persisted so it is reviewable, never silently
    # treated as qualified. Rejected rows are reported and never persisted.
    qualified: list[dict] = []
    needs_review: list[dict] = []
    rejected: list[dict] = []
    for record in discovery.records:
        qualification = (record.get("raw_metadata") or {}).get("qualification")
        verdict = qualification.get("verdict") \
            if isinstance(qualification, dict) else None
        if verdict == REJECTED:
            rejected.append({
                "url": record.get("website") or record.get("name"),
                "name": record.get("name"),
                "verdict": verdict,
                "kind": (qualification or {}).get("kind")
                if isinstance(qualification, dict) else "",
                "reason": (qualification or {}).get("reason", "")
                if isinstance(qualification, dict) else "",
                "readiness": "rejected",
            })
            continue
        if verdict == QUALIFIED:
            qualified.append(record)
        else:
            needs_review.append(record)

    enrichment = _build_enrichment(fetcher)
    enriched = enrichment.enrich_records(qualified + needs_review)

    ingest = ingest_station_discovery(repository, enriched.records)
    # Assessment stage (separate from discovery/enrichment): assess each
    # ingested station from its STORED evidence and write only the
    # assessment columns. A failure here never fails the run.
    assessed = 0
    assessment_failures = 0
    if hasattr(repository, "set_station_assessment"):
        from discovery.radio.reassess import reassess_station
        from stations.service import _identity_string
        for record in enriched.records:
            key = _identity_string(record)
            if not key:
                continue
            try:
                if reassess_station(repository, key) is not None:
                    assessed += 1
            except Exception:
                assessment_failures += 1
    # Only provider-stage failures are search failures. Homepage/priority-page
    # fetch failures from the pipeline are counted under their own category.
    all_failures = list(getattr(discovery, "failures", None) or [])
    provider_failures = sum(1 for f in all_failures
                            if getattr(f, "stage", None) == "provider")
    pipeline_failures = len(all_failures) - provider_failures
    return {
        "provider": _provider_label(provider),
        "queries_run": requests_issued(provider, default=len(discovery.queries)),
        "searches_succeeded": max(0, len(discovery.queries) - provider_failures),
        "searches_failed": provider_failures,
        "candidates_found": len(discovery.records),
        "candidates_qualified": len(qualified),
        "needs_review_stored": len(needs_review),
        "quarantined": len(rejected),
        "records_ingested": int(ingest.get("records_accepted") or 0),
        "duplicates_skipped": int(ingest.get("duplicates_removed") or 0)
                              + int(ingest.get("merged") or 0),
        "duplicates": int(ingest.get("duplicates_removed") or 0)
                      + int(ingest.get("merged") or 0),
        "failures": len(all_failures) + enriched.failure_count
                    + len(ingest.get("failures") or []),
        "failure_categories": {"provider": provider_failures,
                               "pipeline": pipeline_failures,
                               "enrichment": enriched.failure_count,
                               "ingest": len(ingest.get("failures") or []),
                               "assessment": assessment_failures},
        "assessed": assessed,
        "cache_hits": int(getattr(provider, "cache_hits", 0) or 0),
        "rotation_cell": cell.key if cell else None,
        "skipped_known_domains": list(engine.skipped_known),
    }


def _fresh_known_domains(repository) -> set[str]:
    """Canonical domains already stored with a FRESH assessment.

    These are not fetched again by discovery (HTTP saving only). Stale or
    never-assessed stations are fetched normally so they can be refreshed.
    """
    if not hasattr(repository, "list_station_assessment_rows"):
        return set()
    from datetime import datetime, timedelta, timezone
    from discovery.radio.assessment import FRESHNESS_DAYS, _parse_ts
    cutoff = datetime.now(timezone.utc) - timedelta(
        days=FRESHNESS_DAYS["official_website"])
    out: set[str] = set()
    try:
        rows = repository.list_station_assessment_rows()
    except Exception:
        return set()
    for row in rows:
        assessed = _parse_ts(row.get("assessed_at"))
        domain = row.get("domain")
        if domain and assessed is not None and assessed >= cutoff \
                and not (row.get("intelligence_assessment") or {}).get("stale"):
            out.add(domain)
    return out
