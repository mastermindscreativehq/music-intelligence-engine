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
    with storage.privileged_transaction():
        if assignee and storage.auth_get_user_by_id(assignee) is None:
            raise OpError(404, "user_not_found", "unknown assignee")
        before = storage.vault_record_states(category, ids)
        missing = [i for i in ids if i not in before]
        if missing:
            raise OpError(404, "records_not_found",
                          f"{len(missing)} record(s) do not exist", missing[:20])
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
            before, {"records": after, "forced": force})
        counts = storage.vault_tier_counts(category)
    return {"updated": updated, "category": category, "target_ids": ids,
            "tier_counts": counts}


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
        storage.vault_release(category, ids, None, request["user_id"])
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
    from discovery import spend
    day = spend.utc_day()
    budget = spend.daily_request_budget()
    try:
        used = spend.requests_recorded_on(storage, day)
    except spend.SpendCapExceeded:
        used = budget
    return {"day": day, "daily_budget": budget, "used": used,
            "remaining": max(0, budget - used),
            "per_run_max": spend.SEARCH_REQUESTS_PER_RUN}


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
