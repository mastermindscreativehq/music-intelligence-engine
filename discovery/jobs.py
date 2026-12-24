"""Reusable, automation-facing discovery job dispatcher (Phase 11).

n8n (or any scheduler) POSTs ONE structured job; this module validates the
envelope and dispatches to the organization-type runner
(``discovery/<type>/``). Execution is synchronous here (``run_discovery_job``
kept for direct callers/tests); the hosted API submits the validated job to
``discovery.async_discovery`` instead, which runs the SAME pipeline on a
background worker and returns 202 immediately. Either way the run is
persisted to the repository's ``discovery_jobs`` ledger so every automated
run answers: when it ran, on what configuration, through which provider, how
many queries/candidates/records/duplicates/failures, and whether it
completed.

Job envelope (JSON object):

    {
      "organization_type": "dj",       # required; 'dj' | 'radio' | 'station'
      "patterns": [...],               # RESERVED, optional (per-type)
      ...DiscoveryRequest fields...    # query, genre, country,
                                       #   state_or_region, city, language,
                                       #   limit (station_type)
    }

The shared ``DiscoveryRequest`` contract is reused verbatim: no second,
incompatible request model is invented. Per-type query construction stays in
the existing deterministic builders (e.g. ``discovery.djs.pipeline``);
``patterns`` is accepted, validated, and recorded for audit as a reserved
extension lane — today's DJ runner keeps using the deterministic builder,
so a job can never inject fabricated query intent.

Rules that must NEVER be broken here:

- No fabricated results, geography, emails, phones, handles, or station
  affiliations — the underlying pipeline only stores observed facts.
- Provider failures are recorded as failures, never invented as results.
- The SerpAPI key is never written to a report, a stored config, or a log.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Callable

from discovery import events as ev
from discovery.djs.http_provider import DiscoveryProviderNotConfigured
from discovery.models import DiscoveryRequest, utc_now_iso

logger = logging.getLogger("mie.discovery.jobs")

# Organization types the dispatcher can run today. Adding a future type is a
# new ``discovery/<type>/jobs.py`` runner registered below — the API surface,
# the run ledger, and the envelope do not change.
#
# ``station`` is an accepted alias for ``radio``: station deep-research is the
# radio target type (``discovery.radio``); both names select the same runner.
SUPPORTED_ORGANIZATION_TYPES = (
    "dj", "radio", "station",
    "playlist_curator", "music_blog", "label_ar",
    "festival_event", "influencer_creator", "other_target",
)

# Fields that belong to the automation envelope, not to DiscoveryRequest.
_ENVELOPE_FIELDS = frozenset(("organization_type", "patterns"))

_PATTERN_MAX_LEN = 200
_PATTERN_MAX_ITEMS = 20

_RUNNERS: dict[str, Callable[..., dict]] = {}


def _load_runners() -> dict[str, Callable[..., dict]]:
    """Lazily import the per-type runners (keeps imports stdlib-only)."""
    if not _RUNNERS:
        from discovery.djs.jobs import run_dj_discovery_job
        from discovery.radio.jobs import run_radio_discovery_job
        from discovery.industry_targets.jobs import run_industry_target_job
        _RUNNERS["dj"] = run_dj_discovery_job
        _RUNNERS["radio"] = run_radio_discovery_job
        _RUNNERS["station"] = run_radio_discovery_job
        for _cat in (
            "playlist_curator", "music_blog", "label_ar",
            "festival_event", "influencer_creator", "other_target",
        ):
            _RUNNERS[_cat] = (
                lambda repo, cfg, *, fetcher=None, request_budget=None, _c=_cat:
                run_industry_target_job(
                    repo, cfg, category=_c, fetcher=fetcher,
                    request_budget=request_budget,
                )
            )
    return _RUNNERS


def _validate_patterns(raw: Any) -> list[str] | None:
    """Validate the reserved ``patterns`` extension lane (or None)."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError("'patterns' must be a list of strings")
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("'patterns' entries must be non-empty strings")
        if len(item) > _PATTERN_MAX_LEN:
            raise ValueError(
                f"'patterns' entries must be <= {_PATTERN_MAX_LEN} characters")
        text = " ".join(item.split())
        if text and text not in cleaned:
            cleaned.append(text)
        if len(cleaned) > _PATTERN_MAX_ITEMS:
            raise ValueError(
                f"'patterns' must contain at most {_PATTERN_MAX_ITEMS} entries")
    return cleaned or None


def _build_config(payload: Any) -> tuple[str, dict, list[str] | None]:
    """Split + validate the job envelope into (org_type, config, patterns).

    ``config`` contains ONLY shared ``DiscoveryRequest`` fields; the shared
    contract's ``from_dict`` runs here so malformed jobs fail fast (400)
    before any provider or repository call.
    """
    if not isinstance(payload, dict):
        raise ValueError("job body must be a JSON object")
    org_type = payload.get("organization_type")
    if not isinstance(org_type, str) or not org_type.strip():
        raise ValueError(
            "'organization_type' is required and must be a non-empty string")
    org_type = org_type.strip().lower()
    if org_type not in SUPPORTED_ORGANIZATION_TYPES:
        raise ValueError(
            f"unsupported organization_type {org_type!r}; supported: "
            + ", ".join(SUPPORTED_ORGANIZATION_TYPES))

    request_fields = {k: v for k, v in payload.items()
                      if k not in _ENVELOPE_FIELDS}
    pattern_list = _validate_patterns(payload.get("patterns"))
    request = DiscoveryRequest.from_dict(request_fields)  # raises on bad input
    config = request.to_dict()
    if pattern_list:
        config["patterns"] = pattern_list  # reserved; stored for audit only
    return org_type, config, pattern_list


def prepare_discovery_job(payload: Any) -> tuple[str, dict]:
    """Validate one automation job envelope; returns (org_type, config).

    Raises ``ValueError`` on a malformed envelope (mapped to 400 by the API).
    No discovery work happens here, so the submission endpoint never blocks.
    """
    org_type, config, _patterns = _build_config(payload)
    return org_type, dict(config)


def _base_report(run_id: str, org_type: str, config: dict, started: str, *,
                 status: str, error: str | None = None,
                 completed_at: str | None = None,
                 queries_run: int = 0) -> dict:
    return {
        "run_id": run_id,
        "organization_type": org_type,
        "config": config,
        "provider": None,
        "queries_run": int(queries_run),
        "candidates_found": 0,
        "records_ingested": 0,
        "duplicates": 0,
        "failures": 0,
        "status": status,
        "error": error,
        "started_at": started,
        "completed_at": completed_at,
    }


def failed_run_requests(exc: BaseException, reserved: int,
                        org_type: str | None = None) -> int:
    """Search requests a FAILED run keeps in the spend ledger.

    Radio and DJ runs can fail after they have already searched (enrichment,
    processing or the database write raised). For them the ledger never
    releases a reservation on failure: it keeps the larger of the reservation
    and the attempts the runner reports on the exception (``requests_used``).

    Industry-target runs keep their existing, exact attribution (the runner
    reports ``requests_used``; a pre-flight failure stays zero-cost).
    """
    used = getattr(exc, "requests_used", 0)
    if not isinstance(used, int) or isinstance(used, bool) or used < 0:
        used = 0
    from discovery.serpapi_budget import category_for
    if org_type is not None and category_for(org_type) == "industry":
        return used
    return max(used, int(reserved or 0))


def execute_discovery_job(repository, run_id: str, org_type: str,
                          config: dict, *, fetcher: Any = None,
                          started_at: str | None = None,
                          record_running: bool = False,
                          reserved_requests: int = 0) -> dict:
    """Run ONE prepared discovery job and persist its run ledger report.

    Shared by the synchronous wrapper (``run_discovery_job``) and the
    background scheduler worker. With ``record_running`` the row is first
    rewritten to ``running``; the terminal report is always persisted
    (``completed`` / ``completed_with_failures`` / ``not_configured`` /
    ``failed``) and failures re-raise so the caller decides how to answer.
    Nothing is ever fabricated: unconfigured providers fail honestly.

    ``reserved_requests`` is the search budget the caller reserved for this run
    in the spend ledger (see ``discovery.spend``). The runner may not exceed it.
    A failed radio or DJ run keeps the full reservation (and at least every
    attempt it issued); industry runs keep their exact attribution. See
    :func:`failed_run_requests`. A not-configured run spent nothing and releases it.
    """
    started = started_at or utc_now_iso()
    reserved = int(reserved_requests or 0)
    if record_running:
        repository.record_discovery_job(_base_report(
            run_id, org_type, config, started, status="running",
            queries_run=reserved))
    ev.log_event(logger, "discovery_job_started", run_id=run_id,
                 organization_type=org_type, provider_note=None,
                 reserved_patterns=bool(config.get("patterns")))

    runner = _load_runners()[org_type]
    try:
        result = runner(repository, dict(config), fetcher=fetcher,
                        request_budget=reserved or None)
    except DiscoveryProviderNotConfigured as exc:
        report = _base_report(run_id, org_type, config, started,
                              status="not_configured", error=str(exc),
                              completed_at=utc_now_iso())
        repository.record_discovery_job(report)
        ev.log_event(logger, "discovery_job_failed", run_id=run_id,
                     status="not_configured", reason=str(exc))
        raise
    except Exception as exc:  # never swallow an unexpected failure
        message = f"{type(exc).__name__}: {exc}"
        report = _base_report(run_id, org_type, config, started,
                              status="failed", error=message,
                              completed_at=utc_now_iso(),
                              queries_run=failed_run_requests(
                                  exc, reserved, org_type))
        try:
            repository.record_discovery_job(report)
        except Exception:
            logger.exception("discovery_job ledger write failed run=%s",
                             run_id)
        ev.log_event(logger, "discovery_job_failed", run_id=run_id,
                     status="failed", reason=message)
        raise

    failures = int(result.get("failures") or 0)
    report = {
        "run_id": run_id,
        "organization_type": org_type,
        "config": config,
        "provider": result.get("provider"),
        "queries_run": int(result.get("queries_run") or 0),
        "candidates_found": int(result.get("candidates_found") or 0),
        "records_ingested": int(result.get("records_ingested") or 0),
        "duplicates": int(result.get("duplicates") or 0),
        "failures": failures,
        "status": "completed_with_failures" if failures else "completed",
        "error": None,
        "started_at": started,
        "completed_at": utc_now_iso(),
    }
    repository.record_discovery_job(report)
    ev.log_event(
        logger, "discovery_job_completed", run_id=run_id,
        organization_type=org_type, status=report["status"],
        provider=report["provider"], queries=report["queries_run"],
        candidates=report["candidates_found"],
        ingested=report["records_ingested"],
        duplicates=report["duplicates"], failures=report["failures"])
    return report


def run_discovery_job(repository, payload: dict, *, fetcher: Any = None,
                      request_budget: int | None = None) -> dict:
    """Validate + synchronously run one automation discovery job.

    Kept for direct callers and tests. The hosted API validates the envelope
    via :func:`prepare_discovery_job` and submits to the background scheduler
    instead; execution here is byte-for-byte the same pipeline.
    """
    org_type, config = prepare_discovery_job(payload)
    if request_budget is None:
        raw_budget = os.environ.get("MIE_SERPAPI_REQUEST_BUDGET", "").strip()
        if raw_budget:
            try:
                request_budget = int(raw_budget)
            except ValueError as exc:
                raise ValueError(
                    "MIE_SERPAPI_REQUEST_BUDGET must be an integer") from exc
            if request_budget < 1:
                raise ValueError(
                    "MIE_SERPAPI_REQUEST_BUDGET must be at least 1")
    run_id = "job_" + uuid.uuid4().hex[:24]
    started = utc_now_iso()
    # Reserve the search budget and record the run as running under one lock,
    # so concurrent submissions cannot both spend the same remaining requests.
    # SpendCapExceeded propagates before any provider is selected.
    from discovery import spend
    with spend.ledger_guard(repository):
        budget = spend.reserve_budget(repository, category=org_type)
        effective_budget = budget if request_budget is None else min(
            budget, max(0, int(request_budget)))
        repository.record_discovery_job(_base_report(
            run_id, org_type, config, started, status="running",
            queries_run=effective_budget))
    # ``request_budget`` is an optional per-call provider cap. The ledger still
    # reserves the normal daily budget conservatively, while smoke tests and
    # operators can intentionally limit actual paid requests.
    return execute_discovery_job(repository, run_id, org_type, config,
                                 fetcher=fetcher, started_at=started,
                                 reserved_requests=effective_budget)
