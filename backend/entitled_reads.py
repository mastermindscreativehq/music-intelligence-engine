"""Entitlement-scoped directory reads shared by both HTTP adapters.

``backend.app`` (FastAPI, production) and ``backend.routes`` (stdlib
dispatcher) build their station, DJ and industry-target list bodies here, so
the two servers cannot drift apart on who sees what. Every list goes through
the existing quality-aware storage query (dev fixtures, quarantined, rejected
and operator-excluded rows stay hidden, and every filter applies) with the
caller's :class:`auth.entitlements.Scope` added to its WHERE clause.

Signed-out callers get the public teaser: free-pool records only, projected
through allow-lists that carry no contact data.
"""
from __future__ import annotations

from auth import entitlements as ent
from backend.contracts import dj_summary, station_summary
from djs import service as dj_service


def _plan_fields(storage, user, scope, category: str, rows: list) -> tuple[list, dict]:
    """Apply the plan's page cap and build the plan/vault response fields."""
    hidden = storage.vault_hidden_count(category, scope)
    if scope.anonymous:
        return rows, {"teaser": True, "note": ent.TEASER_NOTE,
                      "has_more_in_vault": hidden > 0}
    limit_field = ent.LIMIT_FIELDS[category]
    visible_limit = user.get(limit_field, ent.DEFAULT_LIMIT)
    cap = ent.visible_limit(user, category)
    if cap is not None:
        # Existing per-page behaviour; a true cumulative cap is Phase 1 (H4).
        rows = rows[:cap]
    return rows, {"plan": ent.plan_name(user), "visible_limit": visible_limit,
                  "has_more_in_vault": hidden > 0}


def stations_page(storage, user, *, limit: int, offset: int, q=None,
                  status=None, genre=None, format_filter=None, country=None,
                  min_confidence=None, station_type=None, category=None,
                  qualification_status=None, review_status=None) -> dict:
    scope = ent.scope_for(user)
    extra = {k: v for k, v in (("station_type", station_type),
                               ("category", category),
                               ("qualification_status", qualification_status),
                               ("review_status", review_status)) if v}
    rows, total, dev_excluded, quarantined_excluded = storage.list_stations(
        limit=limit, offset=offset, q=q, status=status, genre=genre,
        format_filter=format_filter, country=country,
        min_confidence=min_confidence, exclude_dev=True,
        exclude_quarantined=True, visibility=scope, **extra)
    rows, plan = _plan_fields(storage, user, scope, "stations", rows)
    summaries = [station_summary(r) for r in rows]
    if scope.anonymous:
        summaries = [ent.teaser_station(s) for s in summaries]
    return {"stations": summaries, "total": total, "limit": limit,
            "offset": offset, "dev_fixtures_excluded": dev_excluded,
            "quarantined_excluded": quarantined_excluded, **plan}


def djs_page(storage, user, *, limit: int, offset: int, **filters) -> dict:
    """``filters`` are the ``dj_service.list_djs`` keyword filters."""
    scope = ent.scope_for(user)
    rows, total, dev_excluded, rejected_excluded = dj_service.list_djs(
        storage, limit=limit, offset=offset, exclude_dev=True,
        exclude_rejected=True, visibility=scope, **filters)
    rows, plan = _plan_fields(storage, user, scope, "djs", rows)
    summaries = [dj_summary(r) for r in rows]
    if scope.anonymous:
        summaries = [ent.teaser_dj(s) for s in summaries]
    return {"djs": summaries, "total": total, "limit": limit,
            "offset": offset, "dev_fixtures_excluded": dev_excluded,
            "rejected_excluded": rejected_excluded, **plan}


def industry_targets_page(storage, user, *, limit: int, offset: int,
                          category=None, country=None) -> dict:
    scope = ent.scope_for(user)
    rows, total = storage.list_industry_targets(
        category=category, country=country, limit=limit, offset=offset,
        visibility=scope)
    rows, plan = _plan_fields(storage, user, scope, "industry_targets", rows)
    targets = []
    for row in rows:
        channels = storage.get_industry_target_channels(row["target_id"])
        if scope.anonymous:
            targets.append(ent.teaser_target(row, len(channels)))
            continue
        item = dict(row)
        item["channels"] = channels
        item["channel_count"] = len(channels)
        targets.append(item)
    return {"industry_targets": targets, "total": total, "limit": limit,
            "offset": offset, **plan}


def scoped_industry_target(storage, user, target_id: str):
    """One industry target the (signed-in) caller may see, else None."""
    if not ent.can_view(storage, user, "industry_targets", target_id):
        return None
    rows, _total = storage.list_industry_targets(
        limit=100000, offset=0, visibility=ent.scope_for(user))
    return next((r for r in rows if r.get("target_id") == target_id), None)


def guard_outreach_recipient(storage, user, payload) -> None:
    """Refuse outreach to an industry target outside the caller's scope.

    ``outreach.service`` resolves an industry target's contact server-side
    from its id alone, so without this check a caller could read a vault-only
    target's email through the outreach record. The error is the same one an
    unknown id produces, so the two cases are indistinguishable.
    """
    recipient = (payload or {}).get("recipient") if isinstance(payload, dict) else None
    if not isinstance(recipient, dict) or recipient.get("target_type") != "industry_target":
        return
    target_id = str(recipient.get("target_id") or recipient.get("identity_key") or "").strip()
    if target_id and not ent.can_view(storage, user, "industry_targets", target_id):
        raise ValueError("industry_target_not_found")
