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


def _plan_fields(storage, user, scope, category: str, rows: list,
                 total: int, offset: int) -> tuple[list, int, dict]:
    """Build the plan/vault response fields for an already-capped listing.

    The cap itself is enforced in SQL: ``scope`` (from
    ``ent.scope_for(user, category)``) confines every query to the plan's
    fixed entitlement window, so no filter, search, sort or page can reach a
    record outside it, and ``total`` already counts only window records.
    The slice below is a belt-and-braces guard on the same rule.
    """
    hidden = storage.vault_hidden_count(category, scope)
    if scope.anonymous:
        return rows, total, {"teaser": True, "note": ent.TEASER_NOTE,
                             "has_more_in_vault": hidden > 0}
    limit_field = ent.LIMIT_FIELDS[category]
    visible_limit = user.get(limit_field, ent.DEFAULT_LIMIT)
    cap = scope.cap
    capped = False
    if cap is not None:
        rows = rows[:max(0, cap - int(offset))]
        total = min(int(total), cap)
        # The pool holds more than the plan allows (independent of filters).
        pool = storage.scope_count(category, scope.uncapped())
        capped = pool is not None and pool > cap
    return rows, total, {"plan": ent.plan_name(user),
                         "visible_limit": visible_limit,
                         "plan_cap_reached": capped,
                         "has_more_in_vault": hidden > 0 or capped}


def stations_page(storage, user, *, limit: int, offset: int, q=None,
                  status=None, genre=None, format_filter=None, country=None,
                  min_confidence=None, station_type=None, category=None,
                  qualification_status=None, review_status=None) -> dict:
    scope = ent.scope_for(user, "stations")
    extra = {k: v for k, v in (("station_type", station_type),
                               ("category", category),
                               ("qualification_status", qualification_status),
                               ("review_status", review_status)) if v}
    rows, total, dev_excluded, quarantined_excluded = storage.list_stations(
        limit=limit, offset=offset, q=q, status=status, genre=genre,
        format_filter=format_filter, country=country,
        min_confidence=min_confidence, exclude_dev=True,
        exclude_quarantined=True, visibility=scope, **extra)
    rows, total, plan = _plan_fields(storage, user, scope, "stations", rows,
                                     total, offset)
    summaries = [station_summary(r) for r in rows]
    if scope.anonymous:
        summaries = [ent.teaser_station(s) for s in summaries]
    return {"stations": summaries, "total": total, "limit": limit,
            "offset": offset, "dev_fixtures_excluded": dev_excluded,
            "quarantined_excluded": quarantined_excluded, **plan}


def djs_page(storage, user, *, limit: int, offset: int, **filters) -> dict:
    """``filters`` are the ``dj_service.list_djs`` keyword filters."""
    scope = ent.scope_for(user, "djs")
    rows, total, dev_excluded, rejected_excluded = dj_service.list_djs(
        storage, limit=limit, offset=offset, exclude_dev=True,
        exclude_rejected=True, visibility=scope, **filters)
    rows, total, plan = _plan_fields(storage, user, scope, "djs", rows,
                                     total, offset)
    summaries = [dj_summary(r) for r in rows]
    if scope.anonymous:
        summaries = [ent.teaser_dj(s) for s in summaries]
    return {"djs": summaries, "total": total, "limit": limit,
            "offset": offset, "dev_fixtures_excluded": dev_excluded,
            "rejected_excluded": rejected_excluded, **plan}


def industry_targets_page(storage, user, *, limit: int, offset: int,
                          category=None, country=None, q=None, genre=None,
                          platform=None, state_or_region=None,
                          has_contact=None) -> dict:
    scope = ent.scope_for(user, "industry_targets")
    rows, total = storage.list_industry_targets(
        category=category, country=country, limit=limit, offset=offset,
        visibility=scope, q=q, genre=genre, platform=platform,
        state_or_region=state_or_region, has_contact=has_contact)
    rows, total, plan = _plan_fields(storage, user, scope, "industry_targets",
                                     rows, total, offset)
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
    # can_view has already applied the pool and the plan window to this id.
    return storage.get_industry_target(target_id)


DJ_KEY_PREFIX = "dj:"


def guard_outreach_recipient(storage, user, payload) -> None:
    """Refuse outreach that names a directory record outside the caller's scope.

    Industry targets: ``outreach.service`` resolves the contact server-side
    from the id alone, so without this check a caller could read a vault-only
    target's email through the outreach record.

    Stations and DJs: the caller supplies the address, but the record is
    stored against the named ``identity_key`` (``dj:<dj_id>`` for DJs), and
    outreach history and opportunities are keyed on it. A record the caller
    may not view (outside their pool, assigned to someone else, or beyond
    their plan window) cannot be named. A ``dj:`` key is always checked as a
    DJ whatever ``target_type`` claims, and every other key as a station, so
    the type cannot be used to skip the check.

    A recipient with no ``identity_key`` names no directory record (a
    free-form contact) and is not checked. Admins are never restricted. The
    error for a hidden record equals the one for an unknown key, so the
    check reveals nothing about which records exist.
    """
    recipient = (payload or {}).get("recipient") if isinstance(payload, dict) else None
    if not isinstance(recipient, dict):
        return
    if recipient.get("target_type") == "industry_target":
        target_id = str(recipient.get("target_id") or recipient.get("identity_key") or "").strip()
        if target_id and not ent.can_view(storage, user, "industry_targets", target_id):
            raise ValueError("industry_target_not_found")
        return
    key = str(recipient.get("identity_key") or "").strip()
    if not key or ent.is_admin(user):
        return
    if key.startswith(DJ_KEY_PREFIX):
        category, record_id = "djs", key[len(DJ_KEY_PREFIX):]
    elif recipient.get("target_type") == "dj":
        category, record_id = "djs", key
    else:
        category, record_id = "stations", key
    if not record_id or not ent.can_view(storage, user, category, record_id):
        raise ValueError("outreach_recipient_not_found")
