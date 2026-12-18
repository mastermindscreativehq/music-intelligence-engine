"""The plan catalog and the truthful ``GET /api/v1/plan`` report.

The entitlement rules themselves live in :mod:`auth.entitlements` (who sees
which pool) and on the ``users`` row (``plan`` and the per-category limits).
This module only *describes* the plans so every page renders one consistent
story, and adds the two plan rules that are not about record visibility:

* custom discovery requests are a Pro/Label feature, with a monthly quota;
* the plan names shown to people (Starter / Pro / Label) map to the stored
  plan ids (``free`` / ``pro`` / ``label``).

Prices are NOT decided in the repository. They come from optional env vars
(``MIE_PRICE_PRO``, ``MIE_PRICE_LABEL``, display strings such as
"$29 / month"); when unset the catalog says pricing is not published yet. The
request quotas default to placeholder values that the owner must confirm
(``MIE_REQUEST_QUOTA_PRO`` / ``MIE_REQUEST_QUOTA_LABEL``).
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from auth import entitlements as ent

PLAN_IDS = ("free", "pro", "label")
PLAN_NAMES = {"free": "Starter", "pro": "Pro", "label": "Label"}
DEFAULT_LIMITS = {"free": 100, "pro": 1000, "label": 10000}
# Placeholder quotas pending an owner decision (see module docstring).
_DEFAULT_REQUEST_QUOTA = {"free": 0, "pro": 5, "label": 20}
CATEGORY_LABELS = {"stations": "radio stations", "djs": "DJs",
                   "industry_targets": "industry targets"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0, int(raw)) if raw else default
    except ValueError:
        return default


def request_quota(plan_id: str) -> int:
    """Custom discovery requests per calendar month (UTC) for *plan_id*."""
    if plan_id == "pro":
        return _env_int("MIE_REQUEST_QUOTA_PRO", _DEFAULT_REQUEST_QUOTA["pro"])
    if plan_id == "label":
        return _env_int("MIE_REQUEST_QUOTA_LABEL", _DEFAULT_REQUEST_QUOTA["label"])
    return 0


def price(plan_id: str):
    if plan_id == "free":
        return "Free"
    value = os.environ.get(f"MIE_PRICE_{plan_id.upper()}", "").strip()
    return value or None


def billing_configured() -> bool:
    """True only once a payment provider is wired (see billing.service)."""
    from billing.service import active_provider
    return active_provider() is not None


def catalog() -> list[dict]:
    plans = []
    for plan_id in PLAN_IDS:
        limit = DEFAULT_LIMITS[plan_id]
        pools = ["Starter pool"] if plan_id == "free" else ["Starter pool", "Pro pool"]
        features = [
            f"Up to {limit:,} {CATEGORY_LABELS[c]}" for c in ent.CATEGORIES
        ] + [
            "Access to: " + " and ".join(pools),
            "My music, song stories and outreach drafting",
            "Send from your own mailbox and track every outreach",
        ]
        quota = request_quota(plan_id)
        if quota:
            features.append(f"{quota} custom discovery requests per month")
        plans.append({
            "id": plan_id, "name": PLAN_NAMES[plan_id], "price": price(plan_id),
            "limits": {c: limit for c in ent.CATEGORIES},
            "pools": pools, "custom_discovery": quota > 0,
            "request_quota": quota, "features": features,
        })
    return plans


def month_start(now: datetime | None = None) -> str:
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-01T00:00:00")


def request_allowance(storage, user) -> dict:
    """Whether *user* may file a custom discovery request now, and why not."""
    if ent.is_admin(user):
        return {"allowed": True, "monthly_quota": None, "used_this_month": 0,
                "reason": None}
    plan_id = ent.plan_name(user)
    quota = request_quota(plan_id)
    used = storage.count_discovery_requests_since(user["user_id"], month_start())
    if quota <= 0:
        reason = "upgrade_required"
    elif used >= quota:
        reason = "quota_reached"
    else:
        reason = None
    return {"allowed": reason is None, "monthly_quota": quota,
            "used_this_month": used, "reason": reason}


def plan_report(storage, user) -> dict:
    """Body of ``GET /api/v1/plan``. Every number comes from the database."""
    configured = billing_configured()
    note_unconfigured = (
        "Online billing is not configured yet (no billing provider). "
        "Plans are assigned by the MIE team; contact them to upgrade.")
    if user is None:
        return {"signed_in": False, "catalog": catalog(),
                "plan": {"id": None, "name": "Signed out",
                         "billing_configured": configured,
                         "upgrade_available": False,
                         "note": note_unconfigured if not configured else ""}}
    from backend import entitled_reads
    plan_id = ent.plan_name(user)
    if plan_id not in PLAN_IDS:
        plan_id = "free"
    usage = {}
    pages = {"stations": entitled_reads.stations_page,
             "djs": entitled_reads.djs_page,
             "industry_targets": entitled_reads.industry_targets_page}
    for category, page in pages.items():
        body = page(storage, user, limit=1, offset=0)
        usage[category] = {
            "available": int(body.get("total") or 0),
            "limit": ent.visible_limit(user, category),
            "assigned_to_you": storage.vault_assigned_count(category, user["user_id"]),
            "more_in_vault": bool(body.get("has_more_in_vault")),
        }
    return {
        "signed_in": True,
        "plan": {"id": plan_id, "name": PLAN_NAMES[plan_id],
                 "is_admin": ent.is_admin(user),
                 "billing_configured": configured,
                 "upgrade_available": configured and plan_id != "label",
                 "note": "" if configured else note_unconfigured},
        "usage": usage,
        "discovery_requests": request_allowance(storage, user),
        "subscription": None,
        "catalog": catalog(),
    }
