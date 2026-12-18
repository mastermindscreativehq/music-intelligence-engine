"""Job runner for US music-industry target discovery."""

from __future__ import annotations

from typing import Any

from discovery.industry_targets.pipeline import (
    create_default_target_engine,
    normalize_category,
)
from discovery.models import DiscoveryRequest


def run_industry_target_job(
    repository: Any,
    config: dict[str, Any],
    *,
    category: str = "other_target",
    fetcher: Any = None,
    request_budget: int | None = None,
) -> dict[str, Any]:
    cat = normalize_category(category)
    req_fields = {
        k: v for k, v in config.items()
        if k in {"query", "country", "state_or_region", "city",
                 "station_type", "genre", "language", "limit"}
    }
    if not req_fields.get("country"):
        req_fields["country"] = "US"
    req = DiscoveryRequest.from_dict(req_fields)
    engine, provider = create_default_target_engine(
        fetcher=fetcher, request_budget=request_budget
    )
    try:
        res = engine.run(req, category=cat, us_only=True)
    except Exception as exc:
        # Preserve actual provider usage when a post-start failure reaches the
        # shared job ledger; pre-flight failures remain zero-cost.
        setattr(exc, "requests_used", int(getattr(provider, "requests_issued", 0)))
        raise

    ingested = 0
    duplicates = 0
    for rec in res.records:
        existing = repository.list_industry_targets(category=cat, limit=500, offset=0)[0]
        existing_ids = {row["target_id"] for row in existing}
        if rec["target_id"] in existing_ids:
            duplicates += 1
        else:
            ingested += 1
        repository.save_industry_target(rec, rec.get("channels") or [])

    return {
        "provider": "serpapi_google" if provider.configured else None,
        "queries_run": int(getattr(provider, "requests_issued", len(res.queries))),
        "candidates_found": len(res.records) + len(res.failures),
        "records_ingested": ingested,
        "duplicates": duplicates,
        "failures": len(res.failures),
    }
