"""Safe reassessment of stored radio stations (assessment stage runner).

Nothing here deletes a record or rewrites a stored fact.

* ``reassess_station`` -- assess from STORED evidence and (unless dry-run)
  write ONLY the assessment columns (``intelligence_assessment``,
  ``assessment_status``, ``assessed_at``).
* ``reverify_station`` -- re-run the CURRENT identity gate against the
  station's own website (bounded HTTP via the existing requalify runner; no
  SerpAPI), re-enrich its known pages, then reassess. A transient network
  failure never downgrades the stored qualification.
* ``dry_run_report`` -- old badge vs new statuses for every station, plus
  the pool records that would fail the release gate. Writes nothing.

CLI::

    python -m discovery.radio.reassess --dry-run              # report only
    python -m discovery.radio.reassess --write                # assessment columns
    python -m discovery.radio.reassess --dry-run --report-out report.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from discovery.models import utc_now_iso
from discovery.radio.assessment import assess_station, eligible_for

ENFORCE_ENV = "MIE_RADIO_ASSESSMENT_ENFORCE"


def open_local_storage(*, allow_postgres: bool = False):
    """Storage for CLI runs: local SQLite unless PostgreSQL is opted into.

    Guards against a stray ``MIE_PG_DSN`` in the shell pointing a local
    command at a hosted database.
    """
    from backend.storage_config import env_db_path, env_dsn, resolve_storage
    if allow_postgres:
        return resolve_storage(pg_dsn=env_dsn(), db_path=env_db_path())
    path = env_db_path()
    if not path:
        raise SystemExit("set MIE_DATABASE_PATH to a local SQLite file "
                         "(or pass --allow-postgres deliberately)")
    return resolve_storage(db_path=path, env={})


def enforcement_enabled() -> bool:
    """Shadow mode unless explicitly enabled (badges + release gate)."""
    return os.environ.get(ENFORCE_ENV, "").strip().lower() in (
        "1", "true", "yes", "on")


def _evidence(storage, key: str) -> dict:
    return {
        "emails": storage.get_station_emails(key),
        "contacts": storage.get_station_contacts(key),
        "submission": storage.get_submission(key),
        "fetches": storage.get_fetches(key) if hasattr(storage, "get_fetches")
        else [],
    }


def reassess_station(storage, identity_key: str, *, write: bool = True,
                     now: datetime | None = None) -> dict | None:
    station = storage.get_station(identity_key)
    if station is None:
        return None
    assessment = assess_station(station, now=now,
                                **_evidence(storage, identity_key))
    if write:
        storage.set_station_assessment(
            identity_key, assessment, assessment["status"],
            assessment["assessed_at"])
    return assessment


def _existing_station(row: dict):
    from discovery.radio.requalify import ExistingStation
    meta = row.get("raw_metadata") or {}
    qual = meta.get("qualification") if isinstance(meta, dict) else {}
    qual = qual if isinstance(qual, dict) else {}
    return ExistingStation(
        station_id=row["identity_key"], name=row.get("name"),
        domain=row.get("domain"), website=row.get("website"),
        current_status=row.get("status"),
        current_verdict=qual.get("verdict"), current_kind=qual.get("kind"),
        current_reason=qual.get("reason"),
        current_country=row.get("country"),
        current_state_or_region=row.get("state_or_region"),
        current_city=row.get("city"),
        current_station_type=row.get("station_type"),
        first_stored_at=row.get("first_stored_at"),
        last_stored_at=row.get("last_stored_at"))


def _record_for_enrichment(row: dict, storage) -> dict:
    """A StationRecord-shaped dict built ONLY from stored fields."""
    key = row["identity_key"]
    record = {k: row.get(k) for k in (
        "name", "website", "domain", "country", "state_or_region", "city",
        "market_area", "station_type", "classification_confidence",
        "classification_evidence", "genres", "formats", "language",
        "description", "social_urls", "source_urls", "discovered_at",
        "last_verified_at", "last_observed_at", "confidence_score",
        "confidence_reasons")}
    record["id"] = key
    record["raw_metadata"] = dict(row.get("raw_metadata") or {})
    record["emails"] = storage.get_station_emails(key)
    record["phone_numbers"] = storage.get_station_phones(key)
    record["contacts"] = []
    submission = storage.get_submission(key) or {}
    if isinstance(submission.get("submission_url"), dict):
        record["submission_url"] = submission["submission_url"]
    return record


def reverify_station(storage, identity_key: str, *, fetcher: Any = None,
                     requalify_fn=None, enrich: bool = True,
                     now: datetime | None = None) -> dict | None:
    """Re-run identity + enrichment for one station, then reassess.

    ``fetcher`` is the HTTP fetcher for station pages (injected in tests; a
    live, robots-aware fetcher otherwise). SerpAPI is never called.
    """
    from discovery.radio.requalify import requalify_record
    row = storage.get_station(identity_key)
    if row is None:
        return None
    if fetcher is None:
        from crawler.http import DEFAULT_USER_AGENT, StdlibHttpFetcher
        from submissions.links import assert_public_url
        fetcher = StdlibHttpFetcher(
            timeout_seconds=15.0, rate_limit_seconds=1.0,
            respect_robots=True, user_agent=DEFAULT_USER_AGENT,
            url_guard=assert_public_url)
    outcome = (requalify_fn or requalify_record)(
        _existing_station(row), fetcher=fetcher)
    steps: dict[str, Any] = {"requalify": outcome.to_dict()}
    if outcome.is_transient_network_failure:
        steps["qualification_written"] = False
        steps["note"] = ("transient network failure; stored qualification "
                         "kept unchanged")
    else:
        storage.update_station_qualification(identity_key, {
            "verdict": outcome.proposed_verdict,
            "kind": outcome.proposed_kind,
            "reason": outcome.reason,
            "evidence": list(outcome.evidence),
            "evaluated_at": outcome.evaluated_at or utc_now_iso(),
            "source": "admin_reverify",
        })
        steps["qualification_written"] = True
    if enrich and outcome.proposed_verdict != "rejected" \
            and not outcome.is_transient_network_failure:
        steps["enrichment"] = reprocess_enrichment(
            storage, identity_key, fetcher=fetcher)
    steps["assessment"] = reassess_station(storage, identity_key, now=now)
    return steps


def reprocess_enrichment(storage, identity_key: str, *,
                         fetcher: Any = None) -> dict:
    """Re-enrich one stored station from its own known pages and re-ingest.

    Uses the existing EnrichmentEngine + ``ingest_station_discovery`` path,
    so ingestion's merge rules (provenance kept, verified facts locked on
    transient failures, operator exclusion untouched) all apply.
    """
    from discovery.radio.enrich_pipeline import EnrichmentEngine
    from stations.service import ingest_station_discovery
    row = storage.get_station(identity_key)
    if row is None:
        return {"ok": False, "error": "unknown station"}
    engine = EnrichmentEngine(fetcher=fetcher) if fetcher is not None \
        else EnrichmentEngine()
    if fetcher is None:
        engine.set_live()
    result = engine.enrich_records([_record_for_enrichment(row, storage)])
    if not result.records:
        return {"ok": False, "failures": [
            {"stage": f.stage, "error_kind": f.error_kind,
             "message": f.message} for f in result.failures]}
    ingest = ingest_station_discovery(storage, result.records)
    return {"ok": True,
            "records_accepted": int(ingest.get("records_accepted") or 0),
            "failures": len(ingest.get("failures") or [])}


def dry_run_report(storage, *, now: datetime | None = None,
                   limit: int = 5000) -> dict:
    """Old badge vs new statuses for every station. Writes nothing."""
    from backend.contracts import derive_station_research_status
    moment = now or datetime.now(timezone.utc)
    rows = storage.list_station_assessment_rows(limit=limit)
    transitions: Counter = Counter()
    statuses: Counter = Counter()
    eligible = Counter()
    pool_failures: list[dict] = []
    stations: list[dict] = []
    for row in rows:
        key = row["identity_key"]
        assessment = assess_station(row, now=moment, **_evidence(storage, key))
        old_badge = derive_station_research_status(row)
        new_status = assessment["status"]
        transitions[f"{old_badge} -> {new_status}"] += 1
        statuses[new_status] += 1
        for tier in ("free_pool", "pro_pool"):
            if assessment["eligibility"][tier]["eligible"]:
                eligible[tier] += 1
        tier = row.get("visibility_tier") or "vault_only"
        if tier in ("free_pool", "pro_pool"):
            ok, failed = eligible_for(assessment, tier)
            if not ok:
                pool_failures.append({"identity_key": key,
                                      "name": row.get("name"), "tier": tier,
                                      "failed": failed})
        stations.append({
            "identity_key": key, "name": row.get("name"),
            "old_badge": old_badge, "identity_status": new_status,
            "score": assessment["score"]["total"],
            "free_pool_eligible":
                assessment["eligibility"]["free_pool"]["eligible"],
            "pro_pool_eligible":
                assessment["eligibility"]["pro_pool"]["eligible"],
            "visibility_tier": tier,
        })
    return {
        "generated_at": moment.isoformat(),
        "mode": "dry_run",
        "stations_assessed": len(rows),
        "identity_status_counts": dict(statuses),
        "badge_transitions": dict(transitions),
        "eligible_counts": dict(eligible),
        "released_but_ineligible": pool_failures,
        "stations": stations,
        "note": ("No row was written. Badges and the release gate change "
                 f"only when {ENFORCE_ENV}=true."),
    }


def write_all(storage, *, now: datetime | None = None,
              limit: int = 5000) -> dict:
    """Write assessment columns for every station (no fact is touched)."""
    counts: Counter = Counter()
    for row in storage.list_station_assessment_rows(limit=limit):
        assessment = reassess_station(storage, row["identity_key"], now=now)
        if assessment:
            counts[assessment["status"]] += 1
    return {"written": sum(counts.values()), "status_counts": dict(counts)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reassess stored radio stations from stored evidence.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="report only; writes nothing")
    mode.add_argument("--write", action="store_true",
                      help="write the assessment columns only")
    parser.add_argument("--report-out", help="write the JSON report here")
    parser.add_argument("--limit", type=int, default=5000)
    parser.add_argument("--allow-postgres", action="store_true",
                        help="use MIE_PG_DSN/DATABASE_URL instead of the "
                             "local SQLite MIE_DATABASE_PATH (off by default)")
    args = parser.parse_args(argv)
    storage = open_local_storage(allow_postgres=args.allow_postgres)
    if args.dry_run:
        report = dry_run_report(storage, limit=args.limit)
        summary = {k: v for k, v in report.items() if k != "stations"}
    else:
        report = write_all(storage, limit=args.limit)
        summary = report
    if args.report_out:
        with open(args.report_out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, default=str)
    json.dump(summary, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
