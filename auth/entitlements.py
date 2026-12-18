"""Central entitlement rules for station, DJ and industry-target data.

Every read of the curated directories goes through this module. Routes never
make their own visibility decision: they ask for a :class:`Scope` (list reads)
or call :func:`can_view` (per-record reads). Storage turns a scope into SQL
with :func:`scope_sql`, and :func:`record_visible` applies the identical rule
in Python, so the list and the per-record paths can never disagree.

Roles
    anonymous  signed out. Lists get a free-pool *teaser* with contact data
               removed (:func:`teaser_station` etc.); per-record reads are 401.
    starter    plan ``free``. Sees ``free_pool`` plus records assigned to them.
    pro/label  plan ``pro`` / ``label``. Sees ``free_pool`` and ``pro_pool``
               plus records assigned to them.
    admin      ``users.is_admin``. Sees everything.

Assignment is exclusive: a record with an ``assigned_user_id`` is visible only
to that user and to admins, whatever pool it sits in. Anything unexpected (an
unknown plan, a missing or unknown tier) fails closed.
"""
from __future__ import annotations

from dataclasses import dataclass

CATEGORIES = ("stations", "djs", "industry_targets")

TIER_VAULT = "vault_only"
TIER_FREE = "free_pool"
TIER_PRO = "pro_pool"
TIERS = (TIER_VAULT, TIER_FREE, TIER_PRO)

ROLE_ANONYMOUS = "anonymous"
ROLE_STARTER = "starter"
ROLE_PRO = "pro"
ROLE_LABEL = "label"
ROLE_ADMIN = "admin"
ROLES = (ROLE_ANONYMOUS, ROLE_STARTER, ROLE_PRO, ROLE_LABEL, ROLE_ADMIN)

_PLAN_ROLES = {"free": ROLE_STARTER, "starter": ROLE_STARTER,
               "pro": ROLE_PRO, "label": ROLE_LABEL}

_ROLE_TIERS = {
    ROLE_ANONYMOUS: (TIER_FREE,),
    ROLE_STARTER: (TIER_FREE,),
    ROLE_PRO: (TIER_FREE, TIER_PRO),
    ROLE_LABEL: (TIER_FREE, TIER_PRO),
}

# Per-category limit column on ``users`` and the default when it is missing.
LIMIT_FIELDS = {"stations": "station_limit", "djs": "dj_limit",
                "industry_targets": "industry_target_limit"}
DEFAULT_LIMIT = 100


def is_admin(user) -> bool:
    if not user:
        return False
    flag = user.get("is_admin")
    if isinstance(flag, str):
        return flag.strip().lower() in ("1", "true", "t", "yes")
    return bool(flag)


def role_of(user) -> str:
    """The caller's entitlement role. Unknown plans fall back to Starter."""
    if not user:
        return ROLE_ANONYMOUS
    if is_admin(user):
        return ROLE_ADMIN
    plan = str(user.get("plan") or "free").strip().lower()
    return _PLAN_ROLES.get(plan, ROLE_STARTER)


@dataclass(frozen=True)
class Scope:
    """What one caller may see. ``unrestricted`` is true only for admins.

    ``cap`` (with ``category``) is the plan's per-category record limit. When
    set, the caller's entitlement is a fixed *window*: the first ``cap``
    records of their pool in a canonical order that no request parameter can
    change (records assigned to them first, then by record key). Every list,
    count, search, filter, sort and page, and every per-record read, is
    confined to that window, so changing the query can never reach record
    ``cap + 1``.
    """
    role: str
    tiers: tuple = ()
    user_id: str | None = None
    category: str | None = None
    cap: int | None = None

    @property
    def unrestricted(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def anonymous(self) -> bool:
        return self.role == ROLE_ANONYMOUS

    def uncapped(self) -> "Scope":
        """The same pool without the plan window (for 'is there more?')."""
        return Scope(role=self.role, tiers=self.tiers, user_id=self.user_id)


# Record key column per category (the window's canonical tiebreak order).
KEY_COLUMNS = {"stations": "identity_key", "djs": "dj_id",
               "industry_targets": "target_id"}


def scope_for(user, category: str | None = None) -> Scope:
    """The caller's scope; with *category*, signed-in plans are capped.

    Signed-out callers keep the uncapped free-pool teaser (contact-free, and
    the free pool itself is held to the Starter cap by the vault-release
    rule). Admins are never capped."""
    if category is not None and category not in CATEGORIES:
        raise ValueError(f"unknown category {category!r}")
    role = role_of(user)
    if role == ROLE_ADMIN:
        return Scope(role=role, tiers=TIERS, user_id=user.get("user_id"),
                     category=category)
    user_id = (user or {}).get("user_id") if role != ROLE_ANONYMOUS else None
    cap = None
    if category is not None and role != ROLE_ANONYMOUS:
        cap = visible_limit(user, category)
    return Scope(role=role, tiers=_ROLE_TIERS[role], user_id=user_id or None,
                 category=category, cap=cap)


def _pool_sql(scope: Scope, placeholder: str):
    tier = f"COALESCE(visibility_tier, '{TIER_VAULT}')"
    unassigned = "COALESCE(assigned_user_id, '') = ''"
    if scope.tiers:
        marks = ", ".join([placeholder] * len(scope.tiers))
        pool = f"({tier} IN ({marks}) AND {unassigned})"
        params = list(scope.tiers)
    else:
        pool, params = "(1 = 0)", []
    if scope.user_id:
        sql = f"({pool} OR COALESCE(assigned_user_id, '') = {placeholder})"
        params.append(scope.user_id)
    else:
        sql = f"({pool})"
    return sql, params


def scope_sql(scope: Scope | None, placeholder: str = "?",
              table: str | None = None):
    """``(sql, params)`` restricting a directory table to *scope*.

    Returns ``None`` when no restriction applies (admin, or no scope given by
    an internal caller). The clause never evaluates to NULL, so ``NOT (...)``
    is a correct complement (used for the hidden-record count).

    A capped scope adds the entitlement window, which needs the physical
    *table* name (``organizations`` for stations on PostgreSQL). A capped
    scope without a table raises instead of silently dropping the cap.
    """
    if scope is None or scope.unrestricted:
        return None
    sql, params = _pool_sql(scope, placeholder)
    if scope.cap is None:
        return sql, params
    if not table or scope.category not in KEY_COLUMNS:
        raise ValueError("a capped scope needs its category and table")
    key = KEY_COLUMNS[scope.category]
    # The window is computed over the caller's whole pool, never over the
    # request's filters, so filters can only narrow it. Unqualified columns
    # inside the subquery bind to its own FROM table.
    window = (
        f"{key} IN (SELECT {key} FROM {table} WHERE {sql} "
        "ORDER BY CASE WHEN COALESCE(assigned_user_id, '') = '' "
        f"THEN 1 ELSE 0 END, {key} LIMIT {int(scope.cap)})")
    return f"({sql} AND {window})", params + params


def record_visible(scope: Scope, tier, assigned_user_id) -> bool:
    """Python twin of :func:`scope_sql` for one record."""
    if scope.unrestricted:
        return True
    assigned = str(assigned_user_id or "")
    if assigned:
        return bool(scope.user_id) and assigned == scope.user_id
    return (tier or TIER_VAULT) in scope.tiers


def can_view(storage, user, category: str, record_id: str) -> bool:
    """Whether *user* may read one record. Signed-out callers never may.

    Unknown records are not visible. Admins see every existing record.
    """
    if category not in CATEGORIES:
        raise ValueError(f"unknown category {category!r}")
    scope = scope_for(user, category)
    if scope.anonymous:
        return False
    visibility = storage.record_visibility(category, record_id)
    if visibility is None:
        return False
    tier, assigned = visibility
    if not record_visible(scope, tier, assigned):
        return False
    if scope.cap is not None:
        # In the pool, but also inside the plan window? (A detail read by id
        # must not reach a record the capped lists never show.)
        return bool(storage.record_in_scope(category, record_id, scope))
    return True


def visible_limit(user, category: str) -> int | None:
    """The plan's per-category record limit; ``None`` for admins."""
    if is_admin(user):
        return None
    value = (user or {}).get(LIMIT_FIELDS[category])
    try:
        return max(0, int(value)) if value is not None else DEFAULT_LIMIT
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def plan_name(user) -> str:
    return str((user or {}).get("plan") or "free")


# -- signed-out teaser projections ------------------------------------------
#
# Signed-out visitors see that a record exists and what it is, never how to
# reach it. Projections are allow-lists, so a new contact column can never
# leak into the teaser by default.

TEASER_STATION_FIELDS = (
    "identity_key", "identity_kind", "name", "organization_type", "country",
    "state_or_region", "city", "market_area", "station_type",
    "confidence_score", "status", "genres", "formats", "discovered_at",
    "last_observed_at", "location_status", "research_status",
)
TEASER_DJ_FIELDS = (
    "dj_id", "name", "stage_name", "role", "program", "station_key",
    "station_name", "platform", "country", "state_or_region", "city",
    "genres", "formats", "discovered_at", "last_observed_at",
    "location_status", "has_contact", "classification_status",
)
TEASER_TARGET_FIELDS = (
    "target_id", "category", "name", "role", "organization", "platform",
    "country", "state_or_region", "city", "genres", "formats",
    "discovered_at", "last_observed_at",
)
# Never present in any teaser, whatever the projection says.
CONTACT_FIELDS = frozenset((
    "website", "domain", "email", "emails", "phone", "phones", "contacts",
    "channels", "submission", "submission_routes", "social_urls",
    "social_channels", "source_urls", "verification", "raw_metadata",
))


def _teaser(summary: dict, fields: tuple) -> dict:
    out = {k: summary.get(k) for k in fields if k not in CONTACT_FIELDS}
    out["teaser"] = True
    return out


def teaser_station(summary: dict) -> dict:
    """Signed-out view of a ``station_summary`` row."""
    out = _teaser(summary, TEASER_STATION_FIELDS)
    out["links"] = {"self": f"/api/v1/stations/{summary['identity_key']}"}
    return out


def teaser_dj(summary: dict) -> dict:
    """Signed-out view of a ``dj_summary`` row."""
    out = _teaser(summary, TEASER_DJ_FIELDS)
    out["links"] = {"self": f"/api/v1/djs/{summary['dj_id']}"}
    return out


def teaser_target(row: dict, channel_count: int = 0) -> dict:
    """Signed-out view of an industry target (no channels at all)."""
    out = _teaser(row, TEASER_TARGET_FIELDS)
    out["channels"] = []
    out["channel_count"] = int(channel_count)
    return out


TEASER_NOTE = ("Public preview: sign in to see contact details, "
               "submission routes and your full plan pool.")
