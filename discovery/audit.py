"""Read-only discovery data audit (Discovery Data Audit, D2).

Reports what is actually stored: radio stations and DJs with their
qualification, review and fixture state; provenance (ingestion runs and
discovery job sources); duplicate candidates; the unqualified and
awaiting-review backlog; and the discovery job ledger.

Contract:
- Reads only, through the storage list methods and the existing DJ list
  service. Nothing is written.
- No network access and no SerpAPI or other provider calls.
- Invents nothing. Every number and identifier comes from storage.
- Reports whether provider credentials are configured as booleans only.
  Secret values are never read into the response.
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit

from djs.service import list_djs as list_djs_service

PAGE_SIZE = 500
MAX_LISTED_KEYS = 50
RECENT_JOBS = 25
RECENT_RUNS = 10
LEDGER_LIMIT = 200


def _paged(fetch) -> list[dict]:
    """Collect every row from a storage list method, page by page."""
    rows: list[dict] = []
    offset = 0
    while True:
        page = fetch(PAGE_SIZE, offset)[0]
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        offset += PAGE_SIZE


def _json_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _station_verdict(row: dict) -> str:
    verdict = _json_dict(
        _json_dict(row.get("raw_metadata")).get("qualification")
    ).get("verdict")
    return verdict if isinstance(verdict, str) and verdict else "unqualified"


def _station_excluded(row: dict) -> bool:
    active = _json_dict(
        _json_dict(row.get("raw_metadata")).get("exclusion")
    ).get("active")
    return active in (True, 1, "true", "1")


def _dj_classification(row: dict) -> str:
    verdict = _json_dict(
        _json_dict(row.get("verification")).get("classification")
    ).get("verdict")
    return verdict if isinstance(verdict, str) and verdict else "unclassified"


def _dj_is_fixture(row: dict) -> bool:
    # Mirror of the stored fixture flag written by dev-seed tooling. Counts
    # for the listing come from storage's own SQL; this flag is for display.
    return _json_dict(row.get("verification")).get("fixture") is True


def _has_source_urls(row: dict) -> bool:
    value = row.get("source_urls")
    if isinstance(value, str):
        return value.strip() not in ("", "[]", "null")
    return bool(value)


def _dj_discovered_from(row: dict) -> str:
    # Provenance: the ingestion source recorded by the DJ discovery pipeline.
    value = _json_dict(row.get("verification")).get("discovered_from")
    return value if isinstance(value, str) and value else "unknown"


def _norm_name(name) -> str:
    return re.sub(r"\W+", " ", str(name or "")).strip().lower()


def _host(url) -> str:
    try:
        host = urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _duplicate_groups(rows, key_fn, basis: str, id_field: str) -> list[dict]:
    groups: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        key = key_fn(row)
        if key:
            groups[key].append(row[id_field])
    return [
        {"basis": basis, "key": key, "ids": ids[:MAX_LISTED_KEYS],
         "count": len(ids)}
        for key, ids in sorted(groups.items()) if len(ids) > 1
    ]


def _station_section(storage) -> tuple[dict, list[dict]]:
    audit_list = getattr(storage, "list_stations_audit", None)
    if audit_list is None:
        audit_list = lambda limit, offset: storage.list_stations(
            limit=limit, offset=offset,
            exclude_dev=False, exclude_quarantined=False)
        rows = _paged(lambda limit, offset: audit_list(limit, offset))
    else:
        # Audit helpers select only scalar summary columns, so avoid repeated
        # COUNT/OFFSET round trips for each 500-row page on hosted PostgreSQL.
        rows = audit_list(1_000_000, 0)[0]
    visibility = getattr(storage, "audit_station_visibility", None)
    if visibility is not None:
        visible_total, fixtures_hidden, hidden_by_review = visibility()
    else:
        visible = storage.list_stations(
            limit=1, offset=0, exclude_dev=True, exclude_quarantined=True)
        visible_total, fixtures_hidden, hidden_by_review = (
            int(visible[1]), int(visible[2]), int(visible[3]))

    verdicts = Counter(_station_verdict(r) for r in rows)
    review_keys = [r["identity_key"] for r in rows
                   if _station_verdict(r) == "needs_review"]
    unqualified_keys = [r["identity_key"] for r in rows
                        if _station_verdict(r) == "unqualified"]
    stored_at = sorted(r.get("first_stored_at") or "" for r in rows)

    duplicates = (
        _duplicate_groups(
            rows, lambda r: _host(r.get("website")) or r.get("domain") or "",
            "website_host", "identity_key")
        + _duplicate_groups(
            rows, lambda r: _norm_name(r.get("name")),
            "normalized_name", "identity_key"))

    section = {
        "total_stored": len(rows),
        "visible_in_listing": visible_total,
        "fixtures_hidden": fixtures_hidden,
        "hidden_by_review_or_exclusion": hidden_by_review,
        "by_qualification_verdict": dict(sorted(verdicts.items())),
        "by_status": dict(sorted(Counter(
            r.get("status") or "unknown" for r in rows).items())),
        "by_identity_kind": dict(sorted(Counter(
            r.get("identity_kind") or "unknown" for r in rows).items())),
        "with_source_urls": sum(1 for r in rows if _has_source_urls(r)),
        "operator_excluded": sum(1 for r in rows if _station_excluded(r)),
        "awaiting_review": {"count": len(review_keys),
                            "identity_keys": review_keys[:MAX_LISTED_KEYS]},
        "unqualified": {"count": len(unqualified_keys),
                        "identity_keys": unqualified_keys[:MAX_LISTED_KEYS]},
        "first_stored_at": {"earliest": stored_at[0] if stored_at else None,
                            "latest": stored_at[-1] if stored_at else None},
        "duplicate_candidates": len(duplicates),
    }
    return section, duplicates


def _dj_section(storage) -> tuple[dict, list[dict]]:
    audit_list = getattr(storage, "list_djs_audit", None)
    if audit_list is None:
        audit_list = lambda limit, offset: list_djs_service(
            storage, limit=limit, offset=offset,
            exclude_dev=False, exclude_rejected=False)
        rows = _paged(lambda limit, offset: audit_list(limit, offset))
    else:
        rows = audit_list(1_000_000, 0)[0]
    visibility = getattr(storage, "audit_dj_visibility", None)
    if visibility is not None:
        visible_total, fixtures_hidden, rejected_hidden = visibility()
    else:
        visible = list_djs_service(
            storage, limit=1, offset=0, exclude_dev=True, exclude_rejected=True)
        visible_total, fixtures_hidden, rejected_hidden = (
            int(visible[1]), int(visible[2]), int(visible[3]))

    classes = Counter(_dj_classification(r) for r in rows)
    review_ids = [r["dj_id"] for r in rows
                  if _dj_classification(r) == "needs_review"]
    unclassified_ids = [r["dj_id"] for r in rows
                        if _dj_classification(r) == "unclassified"]
    duplicates = _duplicate_groups(
        rows, lambda r: _norm_name(r.get("name")), "normalized_name", "dj_id")

    section = {
        "total_stored": len(rows),
        "visible_in_listing": visible_total,
        "fixtures_hidden": fixtures_hidden,
        "fixtures_stored": sum(1 for r in rows if _dj_is_fixture(r)),
        "rejected_hidden": rejected_hidden,
        "by_classification_verdict": dict(sorted(classes.items())),
        "by_platform": dict(sorted(Counter(
            r.get("platform") or "unknown" for r in rows).items())),
        "with_station_affiliation": sum(
            1 for r in rows if r.get("station_name")),
        "with_source_urls": sum(1 for r in rows if _has_source_urls(r)),
        "by_discovered_from": dict(sorted(Counter(
            _dj_discovered_from(r) for r in rows).items())),
        "awaiting_review": {"count": len(review_ids),
                            "dj_ids": review_ids[:MAX_LISTED_KEYS]},
        "unclassified": {"count": len(unclassified_ids),
                         "dj_ids": unclassified_ids[:MAX_LISTED_KEYS]},
        "duplicate_candidates": len(duplicates),
    }
    return section, duplicates


def _jobs_section(storage) -> dict:
    jobs = storage.list_discovery_jobs(limit=LEDGER_LIMIT)
    recent = [{
        "run_id": j["run_id"],
        "organization_type": j["organization_type"],
        "provider": j["provider"],
        "status": j["status"],
        "queries_run": j["queries_run"],
        "candidates_found": j["candidates_found"],
        "records_ingested": j["records_ingested"],
        "duplicates": j["duplicates"],
        "failures": j["failures"],
        # A failed run with no recorded error is reported as such; the audit
        # does not guess a cause.
        "error": j["error"] or None,
        "started_at": j["started_at"],
        "completed_at": j["completed_at"],
    } for j in jobs[:RECENT_JOBS]]
    return {
        "total": len(jobs),
        "by_status": dict(sorted(Counter(j["status"] for j in jobs).items())),
        "by_organization_type": dict(sorted(Counter(
            j["organization_type"] for j in jobs).items())),
        "recent": recent,
    }


def _runs_section(storage) -> dict:
    runs = storage.list_ingestion_runs(limit=LEDGER_LIMIT)
    return {
        "total": len(runs),
        "by_source": dict(sorted(Counter(
            r.get("source") or "unknown" for r in runs).items())),
        "recent": [{
            "run_id": r["run_id"],
            "source": r.get("source"),
            "started_at": r.get("started_at"),
            "completed_at": r.get("completed_at"),
            "records_accepted": r.get("records_accepted"),
            "records_failed": r.get("records_failed"),
        } for r in runs[:RECENT_RUNS]],
    }


def _configuration() -> dict:
    """Booleans only. Credential values are never read into the response."""
    return {
        "serpapi_key_configured": bool(
            os.environ.get("SERPAPI_API_KEY", "").strip()),
        "dj_search_base_url_configured": bool(
            os.environ.get("DJS_SEARCH_BASE_URL", "").strip()),
        "automation_token_configured": bool(
            os.environ.get("MIE_AUTOMATION_TOKEN", "").strip()),
    }


def build_discovery_audit(storage) -> dict:
    """Assemble the read-only audit report from *storage*."""
    stations, station_dupes = _station_section(storage)
    djs, dj_dupes = _dj_section(storage)
    return {
        "read_only": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "configuration": _configuration(),
        "stations": stations,
        "djs": djs,
        "industry_targets": {
            "supported": True,
            "us_only_default": True,
            "categories": [
                "playlist_curator", "music_blog", "label_ar",
                "festival_event", "influencer_creator", "other_target",
            ],
            "total_stored": (
                storage.list_industry_targets(limit=1, offset=0)[1]
                if hasattr(storage, "list_industry_targets") else 0
            ),
        },
        "discovery_jobs": _jobs_section(storage),
        "ingestion_runs": _runs_section(storage),
        "duplicates": {"stations": station_dupes, "djs": dj_dupes},
    }
