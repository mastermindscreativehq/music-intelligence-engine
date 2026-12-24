"""Admin Chamber operations shared by both HTTP adapters.

``backend.app`` (FastAPI, production) and ``backend.routes`` (stdlib
dispatcher) authenticate the caller as an admin and then call these
functions, so the two servers validate, enforce and audit privileged actions
identically. Every state-changing operation writes one ``admin_audit_log``
row with the actor, the action, the target and the before/after state.

Atomicity: each database-only operation (user change, vault release, request
update/fulfil, record delete) runs inside ``storage.privileged_transaction()``
so the change and its audit row commit together or not at all; a failed audit
insert rolls the change back. The checks that guard the change (last-admin,
Starter cap, request quota, assignee conflicts) run inside the same
transaction, under the store's lock, so they cannot race. Discovery launches
start a background job outside the database, so they are audited BEFORE the
job is submitted (fail closed: no audit row, no paid search).

Errors are raised as :class:`OpError` (status, code, message); each adapter
maps it to its own response type.
"""
from __future__ import annotations

import uuid

from auth import entitlements as ent
from billing.plans import DEFAULT_LIMITS, PLAN_IDS

TIERS = ent.TIERS
CATEGORIES = ent.CATEGORIES
REQUEST_CATEGORIES = (
    "station", "dj", "playlist_curator", "music_blog", "label_ar",
    "festival_event", "influencer_creator", "other_target",
)
REQUEST_STATUSES = ("pending", "approved", "fulfilled", "declined")
# Where a fulfilled request's records live, by request category.
REQUEST_DIRECTORY = {"station": "stations", "dj": "djs"}
MAX_BULK = 500
STARTER_POOL_CAP = DEFAULT_LIMITS["free"]


class OpError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


def _bad(message: str, code: str = "bad_request"):
    return OpError(400, code, message)


def _int(params: dict, name: str, default: int, lo: int, hi: int | None) -> int:
    raw = params.get(name)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _bad(f"'{name}' must be an integer") from None
    if value < lo or (hi is not None and value > hi):
        raise _bad(f"'{name}' is out of range")
    return value


def _page(params: dict) -> tuple[int, int]:
    return _int(params, "limit", 50, 1, 200), _int(params, "offset", 0, 0, None)


def _public_user(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {k: row.get(k) for k in (
        "user_id", "email", "name", "plan", "station_limit", "dj_limit",
        "industry_target_limit", "created_at", "last_login_at")} | {
        "is_admin": ent.is_admin(row)}


# -- users -------------------------------------------------------------------

def list_users(storage, params: dict) -> dict:
    limit, offset = _page(params)
    rows, total = storage.admin_list_users(q=params.get("q") or None,
                                           limit=limit, offset=offset)
    return {"users": [_public_user(r) for r in rows], "total": total,
            "limit": limit, "offset": offset,
            "admin_count": storage.admin_count()}


def update_user(storage, actor: dict, user_id: str, payload: dict) -> dict:
    changes = {}
    if "plan" in payload:
        if payload["plan"] not in PLAN_IDS:
            raise _bad("plan must be free, pro, or label")
        changes["plan"] = payload["plan"]
    if "is_admin" in payload:
        if not isinstance(payload["is_admin"], bool):
            raise _bad("is_admin must be true or false")
        changes["is_admin"] = payload["is_admin"]
    for key in ("station_limit", "dj_limit", "industry_target_limit"):
        if key in payload:
            value = payload[key]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise _bad(f"{key} must be a non-negative integer")
            changes[key] = value
    if not changes:
        raise _bad("nothing to change: send plan, is_admin or a limit")
    with storage.privileged_transaction():
        target = storage.auth_get_user_by_id(user_id)
        if target is None:
            raise OpError(404, "user_not_found", "unknown user")
        if (changes.get("is_admin") is False and ent.is_admin(target)
                and storage.admin_count() <= 1):
            raise OpError(409, "last_admin",
                          "the last administrator cannot lose the admin role")
        before = _public_user(target)
        after = _public_user(storage.vault_update_user(user_id, changes))
        storage.record_admin_audit(actor, "user.update", "user", user_id,
                                   before, after)
    return {"user": after}


# -- vault -------------------------------------------------------------------

def _category(value) -> str:
    if value not in CATEGORIES:
        raise _bad("category must be stations, djs, or industry_targets")
    return value


def vault_browse(storage, params: dict) -> dict:
    category = _category(params.get("category") or "stations")
    tier = params.get("tier") or None
    if tier is not None and tier not in TIERS:
        raise _bad("invalid visibility tier")
    assignment = params.get("assignment") or None
    if assignment not in (None, "assigned", "unassigned"):
        raise _bad("assignment must be assigned or unassigned")
    limit, offset = _page(params)
    body = storage.admin_vault_browse(category, tier=tier,
                                      q=params.get("q") or None,
                                      assignment=assignment, limit=limit,
                                      offset=offset)
    assignees = {r["assigned_user_id"] for r in body["records"]
                 if r.get("assigned_user_id")}
    emails = {}
    for uid in assignees:
        row = storage.auth_get_user_by_id(uid)
        emails[uid] = row.get("email") if row else None
    for record in body["records"]:
        uid = record.get("assigned_user_id")
        record["assigned_user_email"] = emails.get(uid) if uid else None
    return {"category": category, "limit": limit, "offset": offset,
            "starter_pool_cap": STARTER_POOL_CAP, **body}


def _record_ids(value) -> list[str]:
    if not isinstance(value, list) or not value:
        raise _bad("target_ids must be a non-empty list")
    if len(value) > MAX_BULK:
        raise _bad(f"at most {MAX_BULK} records per operation")
    ids = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _bad("target_ids must be strings")
        if item.strip() not in ids:
            ids.append(item.strip())
    return ids


MIN_OVERRIDE_REASON = 10


def _override_reason(payload: dict) -> str | None:
    raw = payload.get("override_reason")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise _bad("override_reason must be text")
    text = " ".join(raw.split())[:1000]
    if len(text) < MIN_OVERRIDE_REASON:
        raise _bad(f"override_reason must be at least {MIN_OVERRIDE_REASON} "
                   "characters")
    return text


def _station_release_gate(storage, actor: dict, category: str, ids: list[str],
                          tier, override_reason: str | None) -> dict | None:
    """Radio release gate for stations entering free_pool / pro_pool.

    Eligibility comes ONLY from the stored assessment (evidence). In shadow
    mode (``MIE_RADIO_ASSESSMENT_ENFORCE`` off) ineligible records are
    reported as warnings and released as before. With enforcement on, an
    ineligible record is refused (409) unless ``override_reason`` is given;
    an override marks each such record ``exceptional_release`` (separately
    identified, audited as ``vault.release.exceptional``). It never changes
    any claim status.
    """
    if category != "stations" or tier not in ("free_pool", "pro_pool"):
        return None
    from discovery.radio.assessment import eligible_for
    from discovery.radio.reassess import enforcement_enabled
    evidence = storage.vault_station_evidence(ids)
    ineligible = []
    for record_id in ids:
        ok, failed = eligible_for(
            (evidence.get(record_id) or {}).get("intelligence_assessment"),
            tier)
        if not ok:
            ineligible.append({"record_id": record_id, "failed": failed})
    enforced = enforcement_enabled()
    gate = {"tier": tier, "enforced": enforced,
            "ineligible": ineligible, "exceptional": [],
            "override_reason": None}
    if not ineligible:
        return gate
    if not enforced:
        gate["mode"] = "shadow"
        return gate
    if override_reason is None:
        raise OpError(
            409, "release_gate_failed",
            f"{len(ineligible)} station(s) do not meet the {tier} "
            "requirements; fix the evidence, or release by exception with "
            "an override_reason", ineligible[:50])
    gate["exceptional"] = [i["record_id"] for i in ineligible]
    gate["override_reason"] = override_reason
    return gate


def _apply_exceptional_markers(storage, actor: dict, gate: dict | None,
                               tier) -> None:
    if not gate or not gate.get("exceptional"):
        return
    from discovery.models import utc_now_iso
    failed_by_id = {i["record_id"]: i["failed"] for i in gate["ineligible"]}
    at = utc_now_iso()
    for record_id in gate["exceptional"]:
        storage.vault_set_station_meta_key(record_id, "exceptional_release", {
            "active": True, "tier": tier, "reason": gate["override_reason"],
            "failed_rules": failed_by_id.get(record_id, []),
            "released_at": at, "actor_id": actor.get("user_id"),
        })
        storage.record_admin_audit(
            actor, "vault.release.exceptional", "stations", record_id, None,
            {"tier": tier, "reason": gate["override_reason"],
             "failed_rules": failed_by_id.get(record_id, [])})


def vault_release(storage, actor: dict, payload: dict) -> dict:
    """Move records between tiers and/or (un)assign them, with the Starter cap.

    ``assigned_user_id``: a user id assigns exclusively to that user, ``""``
    clears the assignment, absent leaves it unchanged. A free_pool release
    that would take the Starter pool past its cap is refused with 409 unless
    ``force`` is true, and a forced release is recorded as such.
    """
    category = _category(payload.get("category"))
    ids = _record_ids(payload.get("target_ids"))
    tier = payload.get("visibility_tier")
    if tier is not None and tier not in TIERS:
        raise _bad("invalid visibility tier")
    assignee = payload.get("assigned_user_id")
    if assignee is not None:
        if not isinstance(assignee, str):
            raise _bad("assigned_user_id must be a string")
    if tier is None and assignee is None:
        raise _bad("visibility_tier or assigned_user_id is required")
    force = payload.get("force") is True
    override_reason = _override_reason(payload)
    with storage.privileged_transaction():
        if assignee and storage.auth_get_user_by_id(assignee) is None:
            raise OpError(404, "user_not_found", "unknown assignee")
        before = storage.vault_record_states(category, ids)
        missing = [i for i in ids if i not in before]
        if missing:
            raise OpError(404, "records_not_found",
                          f"{len(missing)} record(s) do not exist", missing[:20])
        gate = _station_release_gate(storage, actor, category, ids, tier,
                                     override_reason)
        # A record sits in the Starter pool when it is free_pool and unassigned.
        in_pool = lambda t, a: t == "free_pool" and not a
        current = storage.vault_pool_count(category, "free_pool")
        projected = current
        for state in before.values():
            new_tier = tier if tier is not None else state["visibility_tier"]
            new_assignee = assignee if assignee is not None else state["assigned_user_id"]
            projected += (int(in_pool(new_tier, new_assignee))
                          - int(in_pool(state["visibility_tier"], state["assigned_user_id"])))
        if projected > max(current, STARTER_POOL_CAP):
            if not force:
                raise OpError(409, "starter_cap_exceeded",
                              f"the Starter pool would hold {projected} {category} "
                              f"(cap {STARTER_POOL_CAP}); demote others first or "
                              "confirm with force")
        updated = storage.vault_release(category, ids, tier, assignee)
        after = storage.vault_record_states(category, ids)
        storage.record_admin_audit(
            actor, "vault.release", category, ",".join(ids),
            before, {"records": after, "forced": force,
                     "release_gate": gate})
        _apply_exceptional_markers(storage, actor, gate, tier)
        if category == "stations" and tier == "vault_only":
            # Back in the vault: an exceptional-release marker no longer
            # applies (the audit log keeps its history).
            for record_id, ev in storage.vault_station_evidence(ids).items():
                if (ev.get("raw_metadata") or {}).get("exceptional_release"):
                    storage.vault_set_station_meta_key(
                        record_id, "exceptional_release", None)
        counts = storage.vault_tier_counts(category)
    return {"updated": updated, "category": category, "target_ids": ids,
            "tier_counts": counts, "release_gate": gate}


# -- discovery requests ------------------------------------------------------

def create_request(storage, user: dict, payload: dict) -> dict:
    from billing.plans import request_allowance
    category = str(payload.get("category") or "").strip()
    if category not in REQUEST_CATEGORIES:
        raise _bad("category must be one of: " + ", ".join(REQUEST_CATEGORIES))
    clean = {"category": category}
    for key, cap in (("genre", 120), ("region", 120), ("notes", 2000)):
        value = payload.get(key)
        if value is not None and not isinstance(value, str):
            raise _bad(f"{key} must be text")
        clean[key] = (value or "").strip()[:cap] or None
    # Quota check and insert in one transaction under the store lock, so two
    # simultaneous submissions cannot both pass the check.
    with storage.privileged_transaction():
        allowance = request_allowance(storage, user)
        if not allowance["allowed"]:
            if allowance["reason"] == "upgrade_required":
                raise OpError(403, "plan_upgrade_required",
                              "custom discovery requests are part of the Pro and Label plans")
            raise OpError(429, "request_quota_reached",
                          f"you have used all {allowance['monthly_quota']} custom "
                          "discovery requests for this month")
        return storage.create_discovery_request(user, clean)


def list_requests(storage, user: dict, params: dict) -> dict:
    status = params.get("status") or None
    if status is not None and status not in REQUEST_STATUSES:
        raise _bad("invalid request status")
    rows = storage.list_discovery_requests(user, status=status)
    return {"requests": rows, "categories": list(REQUEST_CATEGORIES)}


def update_request(storage, actor: dict, request_id: str, payload: dict) -> dict:
    changes = {}
    if "status" in payload and payload["status"] is not None:
        if payload["status"] not in REQUEST_STATUSES:
            raise _bad("invalid request status")
        changes["status"] = payload["status"]
    if "admin_notes" in payload:
        notes = payload["admin_notes"]
        if notes is not None and not isinstance(notes, str):
            raise _bad("admin_notes must be text")
        changes["admin_notes"] = (notes or "").strip()[:2000] or None
    if not changes:
        raise _bad("status or admin_notes is required")
    with storage.privileged_transaction():
        before = storage.get_discovery_request(request_id)
        if before is None:
            raise OpError(404, "request_not_found", "unknown discovery request")
        after = storage.update_discovery_request(request_id, changes)
        storage.record_admin_audit(actor, "request.update", "discovery_request",
                                   request_id, before, after)
    return after


def fulfil_request(storage, actor: dict, request_id: str, payload: dict) -> dict:
    """Assign the chosen records to the requester and mark the request fulfilled."""
    ids = _record_ids(payload.get("target_ids"))
    notes = payload.get("admin_notes")
    if notes is not None and not isinstance(notes, str):
        raise _bad("admin_notes must be text")
    override_reason = _override_reason(payload)
    with storage.privileged_transaction():
        request = storage.get_discovery_request(request_id)
        if request is None:
            raise OpError(404, "request_not_found", "unknown discovery request")
        if request["status"] in ("fulfilled", "declined"):
            raise OpError(409, "request_closed", f"request is already {request['status']}")
        category = _category(payload.get("category") or REQUEST_DIRECTORY.get(
            request["category"], "industry_targets"))
        before_records = storage.vault_record_states(category, ids)
        missing = [i for i in ids if i not in before_records]
        if missing:
            raise OpError(404, "records_not_found",
                          f"{len(missing)} record(s) do not exist", missing[:20])
        taken = [i for i, s in before_records.items()
                 if s["assigned_user_id"] and s["assigned_user_id"] != request["user_id"]]
        if taken:
            raise OpError(409, "records_assigned_elsewhere",
                          f"{len(taken)} record(s) are assigned to another user", taken[:20])
        # Fulfilment hands records to a paying (Pro/Label) user, so stations
        # must meet the pro_pool requirements (or be released by exception).
        gate = _station_release_gate(storage, actor, category, ids,
                                     "pro_pool", override_reason)
        storage.vault_release(category, ids, None, request["user_id"])
        _apply_exceptional_markers(storage, actor, gate, "assigned")
        changes = {"status": "fulfilled"}
        if notes:
            changes["admin_notes"] = notes.strip()[:2000]
        after = storage.update_discovery_request(request_id, changes)
        storage.record_admin_audit(
            actor, "request.fulfil", "discovery_request", request_id,
            {"request": request, "records": before_records},
            {"request": after, "records": storage.vault_record_states(category, ids),
             "category": category})
    return {"request": after, "assigned": len(ids), "category": category}


# -- discovery launcher ------------------------------------------------------

def spend_summary(storage) -> dict:
    """Budget panel data (launcher + dashboard). Never calls SerpAPI.

    ``remaining`` is the TRUE number of searches that can still start today
    after the daily, rolling 168-hour, billing-cycle and SerpAPI-remaining
    limits (0 when the allowance is unknown); ``blocked_by`` names the limit
    that prevents more searches. ``daily_budget``/``used`` keep their meaning
    (daily limit, used today) for older clients.
    """
    from discovery import serpapi_budget as sb
    from discovery import spend
    try:
        summary = sb.display_summary(storage)
    except Exception as exc:  # never break the page over the panel
        summary = {"day": spend.utc_day(), "allowance_known": False,
                   "remaining_today": 0, "blocked_by": "config_error",
                   "blocked_label": sb.LIMIT_LABELS["config_error"],
                   "blocked_message": f"Live searches are blocked: {exc}.",
                   "error": str(exc)}
    daily = summary.get("daily") or {}
    try:
        daily_limit = sb.daily_cap()
    except Exception:
        daily_limit = None
    summary.update({
        "daily_budget": daily.get("limit", daily_limit),
        "used": daily.get("used"),
        "remaining": summary.get("remaining_today", 0),
        "per_run_max": spend.SEARCH_REQUESTS_PER_RUN,
    })
    return summary


def launch_discovery(storage, actor: dict, payload: dict, submit) -> dict:
    """Queue one discovery job under the shared spend budget.

    ``submit(run_id, org_type, config, started_at)`` is the adapter's job
    scheduler; it reserves the budget and raises ``SpendCapExceeded`` before
    any paid provider call when the day's budget is spent."""
    from discovery.jobs import prepare_discovery_job
    from discovery.models import utc_now_iso
    from discovery.spend import SpendCapExceeded
    if submit is None:
        raise OpError(503, "discovery_scheduler_unavailable",
                      "this server has no background discovery worker")
    if not isinstance(payload, dict) or not str(payload.get("query") or "").strip():
        raise _bad("query is required (what to search for)")
    org_type, config = prepare_discovery_job(payload)
    run_id = "job_" + uuid.uuid4().hex[:24]
    started_at = utc_now_iso()
    # The job runs in a background worker that writes through its own
    # connection, so it cannot share a database transaction with the audit
    # row. The audit row is therefore written FIRST: if it cannot be stored,
    # nothing is submitted and no paid search runs. The outcome (refused by
    # the spend cap, or failed to queue) is recorded as a follow-up row.
    storage.record_admin_audit(actor, "discovery.launch", "discovery_job",
                               run_id, None, {"organization_type": org_type,
                                              "config": config})
    try:
        submit(run_id, org_type, config, started_at)
    except SpendCapExceeded as exc:
        storage.record_admin_audit(actor, "discovery.refused", "discovery_job",
                                   run_id, None, {"reason": str(exc), "config": config})
        raise OpError(429, "spend_cap_reached", str(exc)) from None
    except Exception as exc:
        try:
            storage.record_admin_audit(actor, "discovery.failed", "discovery_job",
                                       run_id, None, {"reason": str(exc)[:500]})
        except Exception:
            pass        # the launch row already names the actor and the job
        raise
    return {"run_id": run_id, "organization_type": org_type,
            "status": "queued", "started_at": started_at,
            "spend": spend_summary(storage)}


def list_jobs(storage, params: dict) -> dict:
    limit = _int(params, "limit", 20, 1, 100)
    return {"jobs": storage.list_discovery_jobs(limit=limit),
            "spend": spend_summary(storage)}


def get_job(storage, run_id: str) -> dict:
    run = storage.get_discovery_job(run_id)
    if run is None:
        raise OpError(404, "run_not_found", f"unknown discovery job {run_id!r}")
    return run


# -- stale reservation settlement (admin only; never automatic) -------------

# An unfinished reservation younger than this may belong to a job that is
# still running, whose usage is still growing: it cannot be settled yet.
SETTLE_MIN_AGE_HOURS = 6


def _parse_iso(value):
    from datetime import datetime, timezone
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _age_hours(started_at, now) -> float | None:
    started = _parse_iso(started_at)
    if started is None:
        return None
    return max(0.0, (now - started).total_seconds() / 3600.0)


def reservations(storage, params: dict | None = None) -> dict:
    """Unsettled reservations (oldest first) and recent settlements.

    Every listed reservation is counted in full in the rolling 168-hour
    budget until it finishes or an administrator settles it.
    """
    from datetime import datetime, timezone
    from discovery.serpapi_budget import SPEND_PROVIDER, category_for
    params = params or {}
    limit = _int(params, "limit", 200, 1, 500)
    now = datetime.now(timezone.utc)
    items = []
    for row in storage.list_unsettled_discovery_reservations(limit=limit):
        age = _age_hours(row.get("started_at"), now)
        provider = row.get("provider")
        items.append({
            "run_id": row.get("run_id"),
            "organization_type": row.get("organization_type"),
            "category": category_for(row.get("organization_type")),
            "status": row.get("status"),
            "provider": provider,
            "reserved_requests": int(row.get("queries_run") or 0),
            "started_at": row.get("started_at"),
            "age_hours": None if age is None else round(age, 1),
            "counted_in_budget": provider is None or provider == SPEND_PROVIDER,
            # Unparseable start: never settleable here (age unknown).
            "settleable": age is not None and age >= SETTLE_MIN_AGE_HOURS,
        })
    return {
        "unsettled": items,
        "unsettled_requests": sum(i["reserved_requests"] for i in items
                                  if i["counted_in_budget"]),
        "settle_min_age_hours": SETTLE_MIN_AGE_HOURS,
        "settlements": storage.list_reservation_settlements(limit=20),
    }


def settle_reservation(storage, actor: dict, run_id: str,
                       payload: dict) -> dict:
    """Settle ONE unfinished reservation with an administrator-VERIFIED actual
    search count and a mandatory reason. Nothing is ever settled or released
    automatically; the verified count is never inferred or defaulted."""
    from datetime import datetime, timezone
    from database.vault_store import ReservationSettlementError
    from discovery import spend
    payload = payload or {}
    if "actual_requests" not in payload:
        raise _bad("actual_requests is required: the verified number of "
                   "SerpAPI searches this run actually issued")
    actual = payload.get("actual_requests")
    if not isinstance(actual, int) or isinstance(actual, bool) or actual < 0:
        raise _bad("actual_requests must be a whole number >= 0")
    reason = _reason(payload)
    if not (actor or {}).get("email"):
        raise OpError(403, "forbidden", "an identified administrator is required")
    run = storage.get_discovery_job(run_id)
    if run is None:
        raise OpError(404, "run_not_found", f"unknown discovery job {run_id!r}")
    if run.get("completed_at"):
        raise OpError(409, "already_finished",
                      f"discovery job {run_id!r} is already finished "
                      f"({run.get('status')}); nothing to settle")
    age = _age_hours(run.get("started_at"), datetime.now(timezone.utc))
    if age is None or age < SETTLE_MIN_AGE_HOURS:
        raise OpError(409, "reservation_too_recent",
                      f"reservations can be settled only after "
                      f"{SETTLE_MIN_AGE_HOURS} hours (the job may still be "
                      "running); it stays counted in full until then")
    codes = {"not_found": 404, "already_finished": 409}
    try:
        # Same lock as reservations, so a concurrent reservation never reads
        # a half-applied settlement (no Account API call is made).
        with spend.ledger_guard(storage, prefetch=False):
            record = storage.settle_discovery_reservation(
                run_id, actual_requests=actual, reason=reason, actor=actor)
    except ReservationSettlementError as exc:
        raise OpError(codes.get(exc.code, 400), exc.code, str(exc))
    except spend.SpendCapExceeded as exc:   # lock busy/lost: nothing written
        raise OpError(503, "ledger_busy", str(exc))
    return {"settlement": record}


# -- SerpAPI key cutover (admin only; never automatic) ----------------------

def key_cutovers(storage) -> dict:
    """Recorded key rotations and whether the latest one applies to the key
    this server is running with. Never calls SerpAPI, never returns a key."""
    from datetime import datetime, timezone
    from discovery import serpapi_budget as sb
    _, latest = sb.load_cutover(storage, datetime.now(timezone.utc))
    if latest is not None:
        latest.pop("excluded_requests", None)     # a budget figure; see usage
    active = sb.active_key_fingerprint()
    return {"active_key_fingerprint": active,
            # Use this as cutover_at: when this key first ran here.
            "active_key_first_seen_at":
                storage.serpapi_key_first_seen(active) if active else None,
            "latest": latest,
            "cutovers": storage.list_serpapi_key_cutovers(limit=50)}


def record_key_cutover(storage, actor: dict, payload: dict) -> dict:
    """Record that the SerpAPI key was rotated.

    The administrator states when the new key went live, confirms its
    fingerprint and gives a reason. The key this server is RUNNING with must
    match, and SerpAPI's free Account API must confirm it has searches left:
    that verified count bounds the key later if the Account API is down.
    """
    from datetime import datetime
    from database.vault_store import KeyCutoverError
    from discovery import serpapi_budget as sb
    from discovery import spend
    payload = payload or {}
    reason = _reason(payload)
    late_reason = (_reason(payload, "late_reason")
                   if payload.get("late_reason") is not None else None)
    if not (actor or {}).get("email"):
        raise OpError(403, "forbidden", "an identified administrator is required")
    try:
        cutover_at = datetime.fromisoformat(
            str(payload.get("cutover_at") or "").replace("Z", "+00:00"))
    except ValueError:
        cutover_at = None
    if cutover_at is None or cutover_at.tzinfo is None:
        raise _bad("cutover_at is required: when the new key went live, as "
                   "ISO-8601 with a UTC offset")
    active = sb.active_key_fingerprint()
    if active is None:
        raise OpError(409, "no_active_key", "no SerpAPI key is configured")
    # The submitted value is never echoed: it could be a key pasted by mistake.
    if payload.get("key_fingerprint") != active:
        raise OpError(409, "key_mismatch",
                      "key_fingerprint does not match the key this server is "
                      "running with; the new key may not be live yet")
    snap = sb.account_snapshot(force=True)       # outside every lock
    if snap is None:
        raise OpError(503, "account_unverified",
                      "the SerpAPI Account API could not verify this key's "
                      "allowance; nothing was recorded")
    if snap.searches_left <= sb.reserve():
        raise OpError(409, "allowance_exhausted",
                      f"SerpAPI reports {snap.searches_left} searches left for "
                      "this key, which is within the reserve; nothing was "
                      "recorded")
    try:
        with spend.ledger_guard(storage, prefetch=False):
            record = storage.record_serpapi_key_cutover(
                cutover_at=cutover_at, key_fingerprint=active,
                searches_left=snap.searches_left,
                plan_allowance=snap.searches_per_month,
                renewal_date=snap.renewal_date, checked_at=snap.fetched_at,
                reason=reason, late_reason=late_reason, actor=actor)
    except KeyCutoverError as exc:
        conflict = exc.code in ("key_already_used", "not_after_previous",
                                "late_reason_required")
        raise OpError(409 if conflict else 400, exc.code, str(exc))
    except spend.SpendCapExceeded as exc:   # lock busy/lost: nothing written
        raise OpError(503, "ledger_busy", str(exc))
    return {"cutover": record}


# -- radio station intelligence ---------------------------------------------

QUEUE_STATES = ("needs_review", "incomplete", "stale", "released_ineligible",
                "exceptional", "unassessed", "eligible", "rejected", "all")


def _reason(payload: dict, field: str = "reason") -> str:
    raw = payload.get(field)
    if not isinstance(raw, str) or len(" ".join(raw.split())) < MIN_OVERRIDE_REASON:
        raise _bad(f"{field} is required (at least {MIN_OVERRIDE_REASON} "
                   "characters)")
    return " ".join(raw.split())[:1000]


def _queue_item(row: dict) -> dict:
    assessment = row.get("intelligence_assessment") or None
    meta = row.get("raw_metadata") or {}
    item = {
        "identity_key": row["identity_key"], "name": row.get("name"),
        "website": row.get("website"),
        "visibility_tier": row.get("visibility_tier") or "vault_only",
        "assessment_status": row.get("assessment_status"),
        "assessed_at": row.get("assessed_at"),
        "exceptional_release": bool(
            (meta.get("exceptional_release") or {}).get("active")),
        "review": meta.get("review"),
    }
    if isinstance(assessment, dict):
        item.update({
            "score": (assessment.get("score") or {}).get("total"),
            "missing": assessment.get("missing") or [],
            "stale": assessment.get("stale") or [],
            "eligibility": assessment.get("eligibility"),
        })
    return item


def station_queue(storage, params: dict) -> dict:
    """Admin review queue for stations, filtered by assessment state."""
    from discovery.radio.assessment import eligible_for
    state = params.get("state") or "needs_review"
    if state not in QUEUE_STATES:
        raise _bad("state must be one of: " + ", ".join(QUEUE_STATES))
    limit, offset = _page(params)
    items = []
    for row in storage.list_station_assessment_rows():
        assessment = row.get("intelligence_assessment")
        status = row.get("assessment_status")
        tier = row.get("visibility_tier") or "vault_only"
        item = _queue_item(row)
        keep = state == "all"
        if state == "unassessed":
            keep = not isinstance(assessment, dict)
        elif state == "needs_review":
            keep = status in ("NEEDS_REVIEW", "FOUND_UNVERIFIED")
        elif state == "rejected":
            keep = status == "REJECTED"
        elif state == "incomplete":
            keep = bool(item.get("missing"))
        elif state == "stale":
            keep = bool(item.get("stale"))
        elif state == "exceptional":
            keep = item["exceptional_release"]
        elif state == "eligible":
            keep = isinstance(assessment, dict) and eligible_for(
                assessment, "free_pool")[0]
        elif state == "released_ineligible":
            keep = tier in ("free_pool", "pro_pool") and \
                not eligible_for(assessment, tier)[0]
        if keep:
            items.append(item)
    return {"state": state, "total": len(items), "limit": limit,
            "offset": offset, "items": items[offset:offset + limit],
            "states": list(QUEUE_STATES)}


def station_assessment(storage, key: str) -> dict:
    row = storage.get_station(key)
    if row is None:
        raise OpError(404, "station_not_found", f"unknown station {key!r}")
    meta = row.get("raw_metadata") or {}
    return {"identity_key": key,
            "assessment": row.get("intelligence_assessment"),
            "assessment_status": row.get("assessment_status"),
            "assessed_at": row.get("assessed_at"),
            "review": meta.get("review"),
            "exceptional_release": meta.get("exceptional_release"),
            "exclusion": meta.get("exclusion")}


def station_reassess(storage, actor: dict, key: str, payload: dict, *,
                     fetcher=None) -> dict:
    """Reassess from stored evidence, or re-verify (bounded HTTP, no SerpAPI).

    The reassessment runs outside a privileged transaction (it may fetch
    station pages); the audit row is written first so every action is
    attributable even if the fetch fails.
    """
    from discovery.radio import reassess as ra
    mode = payload.get("mode") or "stored"
    if mode not in ("stored", "reverify"):
        raise _bad("mode must be 'stored' or 'reverify'")
    if storage.get_station(key) is None:
        raise OpError(404, "station_not_found", f"unknown station {key!r}")
    storage.record_admin_audit(actor, f"station.reassess.{mode}", "stations",
                               key, None, {"mode": mode})
    if mode == "stored":
        assessment = ra.reassess_station(storage, key)
        return {"identity_key": key, "mode": mode, "assessment": assessment}
    steps = ra.reverify_station(storage, key, fetcher=fetcher)
    return {"identity_key": key, "mode": mode, **(steps or {})}


def station_reject(storage, actor: dict, key: str, payload: dict) -> dict:
    """Reject (or with ``active: false`` reinstate) via the reversible
    operator exclusion marker, then reassess. Never deletes anything."""
    from discovery.models import utc_now_iso
    from discovery.radio import reassess as ra
    reason = _reason(payload)
    active = payload.get("active", True)
    if not isinstance(active, bool):
        raise _bad("active must be true or false")
    with storage.privileged_transaction():
        evidence = storage.vault_station_evidence([key])
        if key not in evidence:
            raise OpError(404, "station_not_found", f"unknown station {key!r}")
        before = (evidence[key]["raw_metadata"] or {}).get("exclusion")
        marker = {"active": active, "mechanism": "admin_chamber",
                  "reason": reason, "applied_at": utc_now_iso()}
        storage.vault_set_station_meta_key(key, "exclusion", marker)
        storage.record_admin_audit(
            actor, "station.reject" if active else "station.reinstate",
            "stations", key, before, marker)
    assessment = ra.reassess_station(storage, key)
    return {"identity_key": key, "exclusion": marker,
            "assessment_status": (assessment or {}).get("status")}


def station_approve(storage, actor: dict, key: str, payload: dict) -> dict:
    """Record a reviewer's approval next to the assessment.

    Approval NEVER changes a claim status: VERIFIED comes only from evidence.
    It records who/when/why plus the eligibility at that moment; releasing
    still goes through the release gate.
    """
    from discovery.models import utc_now_iso
    reason = _reason(payload)
    with storage.privileged_transaction():
        evidence = storage.vault_station_evidence([key])
        if key not in evidence:
            raise OpError(404, "station_not_found", f"unknown station {key!r}")
        assessment = evidence[key]["intelligence_assessment"]
        if not isinstance(assessment, dict):
            raise OpError(409, "not_assessed",
                          "reassess the station before approving it")
        review = {"decision": "approved", "reason": reason,
                  "at": utc_now_iso(),
                  "assessment_status": assessment.get("status"),
                  "assessed_at": assessment.get("assessed_at"),
                  "eligibility_at_approval": assessment.get("eligibility")}
        before = (evidence[key]["raw_metadata"] or {}).get("review")
        storage.vault_set_station_meta_key(key, "review", review)
        storage.record_admin_audit(actor, "station.approve", "stations", key,
                                   before, review)
    return {"identity_key": key, "review": review}


def serpapi_usage(storage, params: dict) -> dict:
    from discovery import serpapi_budget as sb
    check = str(params.get("account") or "").lower() in ("1", "true", "yes")
    return sb.usage_report(storage, check_account=check)


# -- audit -------------------------------------------------------------------

def audit_log(storage, params: dict) -> dict:
    limit, offset = _page(params)
    rows, total = storage.list_admin_audit(action=params.get("action") or None,
                                           limit=limit, offset=offset)
    return {"entries": rows, "total": total, "limit": limit, "offset": offset}


def delete_record(storage, actor: dict, category: str, record_id: str,
                  before) -> None:
    """Delete one DJ or industry target and audit it, atomically."""
    with storage.privileged_transaction():
        storage.admin_delete_record(category, record_id)
        storage.record_admin_audit(actor, "record.delete", category, record_id,
                                   before, None)
