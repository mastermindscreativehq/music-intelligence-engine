"""Shared storage operations for plans, vault visibility, requests and audit.

Customer-facing directory reads never come through here: they use the
quality-aware list queries with :func:`auth.entitlements.scope_sql`. This
mixin holds the per-record visibility lookup those reads need and the
admin-only operations (vault browser, release/assign, users, discovery
requests, the admin audit log). Both storage backends share it; the only
dialect difference is the placeholder (``?`` / ``%s``) and the station table
name (``stations`` in SQLite, ``organizations`` in PostgreSQL).
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone

from discovery.models import utc_now_iso

TIERS = ("vault_only", "free_pool", "pro_pool")
PLAN_DEFAULT_LIMITS = {"free": 100, "pro": 1000, "label": 10000}
REQUEST_STATUSES = ("pending", "approved", "fulfilled", "declined")

# Columns the admin vault browser shows, normalised across the three tables.
_BROWSE_COLUMNS = {
    "stations": ("identity_key AS record_id, name, country, state_or_region, "
                 "city, genres, domain AS detail, station_type AS subtype"),
    "djs": ("dj_id AS record_id, COALESCE(stage_name, name) AS name, country, "
            "state_or_region, city, genres, platform AS detail, role AS subtype"),
    "industry_targets": ("target_id AS record_id, name, country, "
                         "state_or_region, city, genres, platform AS detail, "
                         "category AS subtype"),
}


class ReservationSettlementError(Exception):
    """A settlement was refused. ``code``: not_found | already_finished |
    invalid_count | invalid_reason | invalid_actor."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class KeyCutoverError(Exception):
    """A key cutover was refused. ``code``: invalid_time | invalid_key |
    invalid_reason | invalid_actor | invalid_allowance | key_already_used |
    not_after_previous | late_reason_required. Messages never contain key
    material."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_FINGERPRINT = re.compile(r"[0-9a-f]{12}")
# Anything that looks like a pasted credential (SerpAPI keys are 64 hex).
_SECRET_LIKE = re.compile(r"[A-Za-z0-9_\-]{32,}")


def _utc_stamp(moment: datetime) -> str:
    """Fixed-width UTC text, so text order is time order."""
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


SETTLED_STATUS = "settled"
_BUDGET_COLUMNS = ("run_id, organization_type, provider, status, queries_run, "
                   "started_at, completed_at")


def _json_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    return []


class VaultStoreMixin:
    _VAULT_TABLES = {"stations": ("stations", "identity_key"), "djs": ("djs", "dj_id"), "industry_targets": ("industry_targets", "target_id")}

    def _vault_table(self, category):
        table, key = self._VAULT_TABLES[category]
        if category == "stations" and getattr(self, "_is_postgres", False):
            table = "organizations"
        return table, key

    # -- per-record visibility (auth.entitlements) ---------------------------

    def record_visibility(self, category, record_id):
        """``(visibility_tier, assigned_user_id)`` for one record, or None.

        Used by ``auth.entitlements.can_view`` for every per-record read."""
        table, key = self._vault_table(category)
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            f"SELECT visibility_tier, assigned_user_id FROM {table} WHERE {key}={ph}",
            (record_id,))
        if row is None:
            return None
        return row.get("visibility_tier"), row.get("assigned_user_id")

    def vault_hidden_count(self, category, scope):
        """How many records *scope* cannot see (0 for an unrestricted scope).

        With a capped scope this includes pool records beyond the plan window."""
        from auth.entitlements import scope_sql
        table, _key = self._vault_table(category)
        clause = scope_sql(scope, self._AUTH_PLACEHOLDER, table)
        if clause is None:
            return 0
        sql, params = clause
        row = self._auth_read_one(f"SELECT COUNT(*) AS n FROM {table} WHERE NOT {sql}", params)
        return int(row["n"]) if row else 0

    def scope_count(self, category, scope):
        """Records in *scope* (with its window, if capped); None if unrestricted."""
        from auth.entitlements import scope_sql
        table, _key = self._vault_table(category)
        clause = scope_sql(scope, self._AUTH_PLACEHOLDER, table)
        if clause is None:
            return None
        sql, params = clause
        row = self._auth_read_one(f"SELECT COUNT(*) AS n FROM {table} WHERE {sql}", params)
        return int(row["n"]) if row else 0

    def record_in_scope(self, category, record_id, scope):
        """Whether one record is inside *scope*, plan window included."""
        from auth.entitlements import scope_sql
        table, key = self._vault_table(category)
        clause = scope_sql(scope, self._AUTH_PLACEHOLDER, table)
        ph = self._AUTH_PLACEHOLDER
        if clause is None:
            row = self._auth_read_one(f"SELECT 1 AS ok FROM {table} WHERE {key}={ph}", (record_id,))
        else:
            sql, params = clause
            row = self._auth_read_one(
                f"SELECT 1 AS ok FROM {table} WHERE {key}={ph} AND {sql}",
                (record_id, *params))
        return row is not None

    # -- admin vault browser -------------------------------------------------

    def admin_vault_browse(self, category, *, tier=None, q=None,
                           assignment=None, limit=50, offset=0):
        """One page of directory records for the admin vault browser.

        ``tier`` filters by visibility tier, ``assignment`` is ``assigned`` or
        ``unassigned``, ``q`` matches the name or the record id."""
        table, key = self._vault_table(category)
        ph = self._AUTH_PLACEHOLDER
        clauses, params = [], []
        if tier:
            clauses.append(f"COALESCE(visibility_tier, 'vault_only') = {ph}")
            params.append(tier)
        if assignment == "assigned":
            clauses.append("COALESCE(assigned_user_id, '') <> ''")
        elif assignment == "unassigned":
            clauses.append("COALESCE(assigned_user_id, '') = ''")
        if q:
            clauses.append(f"(LOWER(COALESCE(name, '')) LIKE {ph} OR LOWER({key}) LIKE {ph})")
            needle = "%" + str(q).strip().lower() + "%"
            params += [needle, needle]
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        columns = _BROWSE_COLUMNS[category]
        rows = self._auth_read_all(
            f"SELECT {columns}, COALESCE(visibility_tier, 'vault_only') AS visibility_tier, "
            f"assigned_user_id FROM {table}{where} ORDER BY name, {key} "
            f"LIMIT {ph} OFFSET {ph}", (*params, int(limit), int(offset)))
        total = self._auth_read_one(f"SELECT COUNT(*) AS n FROM {table}{where}", params)["n"]
        for row in rows:
            row["genres"] = _json_list(row.get("genres"))
        return {"records": rows, "total": int(total),
                "tier_counts": self.vault_tier_counts(category)}

    def vault_tier_counts(self, category):
        """Records per tier (unassigned) plus the number of assigned records."""
        table, _key = self._vault_table(category)
        rows = self._auth_read_all(
            "SELECT COALESCE(visibility_tier, 'vault_only') AS tier, "
            "CASE WHEN COALESCE(assigned_user_id, '') = '' THEN 0 ELSE 1 END AS assigned, "
            f"COUNT(*) AS n FROM {table} GROUP BY 1, 2")
        counts = {t: 0 for t in TIERS}
        counts["assigned"] = 0
        for row in rows:
            if int(row["assigned"]):
                counts["assigned"] += int(row["n"])
            elif row["tier"] in counts:
                counts[row["tier"]] += int(row["n"])
        return counts

    def vault_record_states(self, category, record_ids):
        """``{record_id: {"visibility_tier", "assigned_user_id"}}`` for ids that exist."""
        if not record_ids:
            return {}
        table, key = self._vault_table(category)
        ph = self._AUTH_PLACEHOLDER
        marks = ",".join([ph] * len(record_ids))
        rows = self._auth_read_all(
            f"SELECT {key} AS record_id, COALESCE(visibility_tier, 'vault_only') AS visibility_tier, "
            f"assigned_user_id FROM {table} WHERE {key} IN ({marks})", tuple(record_ids))
        return {r["record_id"]: {"visibility_tier": r["visibility_tier"],
                                 "assigned_user_id": r.get("assigned_user_id") or None}
                for r in rows}

    def vault_pool_count(self, category, tier):
        """Unassigned records currently sitting in *tier*."""
        table, _key = self._vault_table(category)
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            f"SELECT COUNT(*) AS n FROM {table} WHERE COALESCE(visibility_tier, 'vault_only') = {ph} "
            "AND COALESCE(assigned_user_id, '') = ''", (tier,))
        return int(row["n"]) if row else 0

    def vault_assigned_count(self, category, user_id):
        table, _key = self._vault_table(category)
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            f"SELECT COUNT(*) AS n FROM {table} WHERE assigned_user_id = {ph}", (user_id,))
        return int(row["n"]) if row else 0

    def vault_release(self, category, target_ids, visibility_tier=None, assigned_user_id=None):
        """Set the tier and/or the assignee of records. ``assigned_user_id=""`` clears it."""
        table, key = self._vault_table(category)
        sets, values = [], []
        ph = self._AUTH_PLACEHOLDER
        if visibility_tier is not None:
            sets.append(f"visibility_tier={ph}")
            values.append(visibility_tier)
        if assigned_user_id is not None:
            sets.append(f"assigned_user_id={ph}")
            values.append(assigned_user_id or None)
        if not sets:
            raise ValueError("visibility_tier or assigned_user_id is required")
        marks = ",".join([ph] * len(target_ids))
        return self._auth_write(f"UPDATE {table} SET {', '.join(sets)} WHERE {key} IN ({marks})", (*values, *target_ids))

    # -- radio intelligence: release gate helpers ----------------------------
    #
    # ``_auth_*`` based, so they join ``privileged_transaction()``: a release
    # marker and its audit row commit together or not at all.

    def _json_param(self) -> str:
        ph = self._AUTH_PLACEHOLDER
        return f"{ph}::jsonb" if getattr(self, "_is_postgres", False) else ph

    @staticmethod
    def _as_json(value, default):
        if isinstance(value, (dict, list)):
            return value
        if isinstance(value, str) and value:
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return default
        return default

    def vault_station_evidence(self, record_ids):
        """``{identity_key: {"raw_metadata", "intelligence_assessment"}}``."""
        if not record_ids:
            return {}
        table, key = self._vault_table("stations")
        ph = self._AUTH_PLACEHOLDER
        marks = ",".join([ph] * len(record_ids))
        rows = self._auth_read_all(
            f"SELECT {key} AS record_id, raw_metadata, intelligence_assessment "
            f"FROM {table} WHERE {key} IN ({marks})", tuple(record_ids))
        return {r["record_id"]: {
            "raw_metadata": self._as_json(r.get("raw_metadata"), {}),
            "intelligence_assessment": self._as_json(
                r.get("intelligence_assessment"), None)} for r in rows}

    def vault_set_station_meta_key(self, identity_key, meta_key, value):
        """Set (or with ``None`` remove) one ``raw_metadata`` key."""
        table, key = self._vault_table("stations")
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            f"SELECT raw_metadata FROM {table} WHERE {key}={ph}",
            (identity_key,))
        if row is None:
            return 0
        meta = self._as_json(row.get("raw_metadata"), {})
        if not isinstance(meta, dict):
            meta = {}
        if value is None:
            meta.pop(meta_key, None)
        else:
            meta[meta_key] = value
        return self._auth_write(
            f"UPDATE {table} SET raw_metadata={self._json_param()}, "
            f"last_stored_at={ph} WHERE {key}={ph}",
            (json.dumps(meta, ensure_ascii=False), utc_now_iso(),
             identity_key))

    def admin_delete_record(self, category, record_id):
        """Delete one directory record through the ``_auth_*`` hooks.

        Same statement as ``delete_dj`` / ``delete_industry_target`` (their
        channel rows cascade), but it joins an open privileged transaction, so
        an admin delete and its audit row commit together. Returns rowcount."""
        if category not in ("djs", "industry_targets"):
            raise ValueError("only DJ and industry-target records can be deleted")
        table, key = self._vault_table(category)
        return self._auth_write(
            f"DELETE FROM {table} WHERE {key}={self._AUTH_PLACEHOLDER}", (record_id,))

    # -- users ---------------------------------------------------------------

    _USER_COLUMNS = ("user_id, email, name, is_admin, plan, station_limit, dj_limit, "
                     "industry_target_limit, created_at, last_login_at")

    def vault_users(self):
        return self._auth_read_all(f"SELECT {self._USER_COLUMNS} FROM users ORDER BY email")

    def admin_list_users(self, *, q=None, limit=50, offset=0):
        ph = self._AUTH_PLACEHOLDER
        where, params = "", []
        if q:
            where = f" WHERE LOWER(email) LIKE {ph} OR LOWER(COALESCE(name, '')) LIKE {ph}"
            needle = "%" + str(q).strip().lower() + "%"
            params = [needle, needle]
        rows = self._auth_read_all(
            f"SELECT {self._USER_COLUMNS} FROM users{where} ORDER BY email LIMIT {ph} OFFSET {ph}",
            (*params, int(limit), int(offset)))
        total = self._auth_read_one(f"SELECT COUNT(*) AS n FROM users{where}", params)["n"]
        return rows, int(total)

    def admin_count(self):
        row = self._auth_read_one(
            "SELECT COUNT(*) AS n FROM users WHERE is_admin = " + self._AUTH_PLACEHOLDER,
            (True,))
        return int(row["n"]) if row else 0

    def vault_update_user(self, user_id, payload):
        allowed = {"plan", "is_admin", "station_limit", "dj_limit", "industry_target_limit"}
        values = {k: payload[k] for k in allowed if k in payload}
        if "plan" in values:
            default = PLAN_DEFAULT_LIMITS[values["plan"]]
            for k in ("station_limit", "dj_limit", "industry_target_limit"):
                values.setdefault(k, default)
        if "is_admin" in values:
            values["is_admin"] = bool(values["is_admin"])
        if not values:
            return self.auth_get_user_by_id(user_id)
        sets = ", ".join(f"{k}={self._AUTH_PLACEHOLDER}" for k in values)
        self._auth_write(f"UPDATE users SET {sets}, updated_at={self._AUTH_PLACEHOLDER} WHERE user_id={self._AUTH_PLACEHOLDER}", (*values.values(), utc_now_iso(), user_id))
        return self.auth_get_user_by_id(user_id)

    # -- discovery requests --------------------------------------------------

    def create_discovery_request(self, user, payload):
        now = utc_now_iso(); row = {"request_id": "req_" + uuid.uuid4().hex[:24], "user_id": user["user_id"], "user_email": user["email"], "category": payload["category"], "genre": payload.get("genre"), "region": payload.get("region"), "notes": payload.get("notes"), "status": "pending", "admin_notes": None, "created_at": now, "updated_at": now}
        ph = self._AUTH_PLACEHOLDER
        self._auth_write("INSERT INTO discovery_requests (request_id,user_id,user_email,category,genre,region,notes,status,admin_notes,created_at,updated_at) VALUES (" + ",".join([ph]*11) + ")", tuple(row.values()))
        return row

    def list_discovery_requests(self, user, status=None):
        ph = self._AUTH_PLACEHOLDER
        clauses, params = [], []
        if not user.get("is_admin"):
            clauses.append(f"user_id={ph}")
            params.append(user["user_id"])
        if status:
            clauses.append(f"status={ph}")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # A requester sees only their own requests (with the team's note).
        return self._auth_read_all(f"SELECT * FROM discovery_requests{where} ORDER BY created_at DESC", tuple(params))

    def get_discovery_request(self, request_id):
        return self._auth_read_one(
            f"SELECT * FROM discovery_requests WHERE request_id={self._AUTH_PLACEHOLDER}", (request_id,))

    def count_discovery_requests_since(self, user_id, since_iso):
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            f"SELECT COUNT(*) AS n FROM discovery_requests WHERE user_id={ph} AND created_at >= {ph}",
            (user_id, since_iso))
        return int(row["n"]) if row else 0

    def update_discovery_request(self, request_id, payload):
        allowed = {"status", "admin_notes"}; values = {k: payload[k] for k in allowed if k in payload}
        if not values: raise ValueError("status or admin_notes is required")
        sets = ", ".join(f"{k}={self._AUTH_PLACEHOLDER}" for k in values)
        self._auth_write(f"UPDATE discovery_requests SET {sets}, updated_at={self._AUTH_PLACEHOLDER} WHERE request_id={self._AUTH_PLACEHOLDER}", (*values.values(), utc_now_iso(), request_id))
        return self.get_discovery_request(request_id)

    # -- admin audit log -----------------------------------------------------

    def record_admin_audit(self, actor, action, target_type=None, target_id=None,
                           before=None, after=None):
        """Append one privileged-action row. Never updated or deleted."""
        ph = self._AUTH_PLACEHOLDER
        dump = lambda v: None if v is None else json.dumps(v, sort_keys=True, default=str)
        row = ("aud_" + uuid.uuid4().hex[:24], (actor or {}).get("user_id"),
               (actor or {}).get("email"), action, target_type,
               None if target_id is None else str(target_id)[:500],
               dump(before), dump(after),
               # Microseconds keep same-second actions in their real order.
               datetime.now(timezone.utc).isoformat(timespec="microseconds"))
        self._auth_write(
            "INSERT INTO admin_audit_log (audit_id, actor_id, actor_email, action, target_type, "
            "target_id, before_state, after_state, created_at) VALUES (" + ",".join([ph] * 9) + ")", row)
        return row[0]

    def list_admin_audit(self, *, action=None, limit=50, offset=0):
        ph = self._AUTH_PLACEHOLDER
        where, params = "", []
        if action:
            where, params = f" WHERE action={ph}", [action]
        rows = self._auth_read_all(
            f"SELECT * FROM admin_audit_log{where} ORDER BY created_at DESC, audit_id DESC "
            f"LIMIT {ph} OFFSET {ph}", (*params, int(limit), int(offset)))
        total = self._auth_read_one(f"SELECT COUNT(*) AS n FROM admin_audit_log{where}", params)["n"]
        for row in rows:
            for col in ("before_state", "after_state"):
                if isinstance(row.get(col), str):
                    try:
                        row[col] = json.loads(row[col])
                    except (TypeError, ValueError):
                        pass
        return rows, int(total)


    # -- SerpAPI budget ledger & reservation settlement -----------------------
    # Shared by SQLite and PostgreSQL (only the placeholder differs), so both
    # backends run the SAME query and produce the same budget inputs.

    def list_discovery_jobs_for_budget(self, *, started_since: str,
                                       completed_since: str,
                                       limit: int) -> list[dict]:
        """Every ledger row the SerpAPI budget may need, newest first:

        * rows started on/after ``started_since`` (daily and cycle usage);
        * EVERY unfinished reservation (``completed_at IS NULL``), whatever
          its age (stored as NULL or '') -- uncertain usage stays
          counted until settled;
        * finished rows whose ``completed_at`` is on/after ``completed_since``
          (a run that started long before the window but finished inside it).

        Timestamps are ISO-8601 TEXT, so the bounds are a lexical superset;
        the exact rolling-window test happens in Python
        (:func:`discovery.serpapi_budget.rolling_window`).
        """
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_all(
            f"SELECT {_BUDGET_COLUMNS} FROM discovery_jobs "
            f"WHERE started_at >= {ph} OR completed_at IS NULL OR completed_at = '' "
            f"OR completed_at >= {ph} "
            f"ORDER BY started_at DESC, run_id DESC LIMIT {ph}",
            (str(started_since), str(completed_since), int(limit)))

    def list_unsettled_discovery_reservations(self, limit: int = 200
                                              ) -> list[dict]:
        """Unfinished reservations (no ``completed_at``), oldest first."""
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_all(
            f"SELECT {_BUDGET_COLUMNS} FROM discovery_jobs "
            f"WHERE (completed_at IS NULL OR completed_at = '') "
            f"ORDER BY started_at ASC, run_id ASC LIMIT {ph}", (int(limit),))

    def list_reservation_settlements(self, limit: int = 50) -> list[dict]:
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_all(
            "SELECT * FROM discovery_reservation_settlements "
            f"ORDER BY settled_at DESC, settlement_id DESC LIMIT {ph}",
            (int(limit),))

    def settle_discovery_reservation(self, run_id: str, *,
                                     actual_requests: int, reason: str,
                                     actor: dict,
                                     settled_at: str | None = None) -> dict:
        """Settle ONE unfinished reservation with an administrator-verified
        actual search count. Never called automatically.

        In one transaction: the ledger row becomes ``settled`` with
        ``queries_run = actual_requests`` and ``completed_at = settled_at``
        (so the verified usage stays in the rolling window for 168 hours
        after settlement -- never less than it really was), an append-only
        settlement record is written, and the admin audit log names the
        administrator. Any failure rolls all three back.
        """
        if (not isinstance(actual_requests, int)
                or isinstance(actual_requests, bool) or actual_requests < 0):
            raise ReservationSettlementError(
                "invalid_count", "actual_requests must be an integer >= 0")
        if not isinstance(reason, str) or not reason.strip():
            raise ReservationSettlementError("invalid_reason",
                                             "a reason is required")
        email = str((actor or {}).get("email") or "").strip()
        if not email:
            raise ReservationSettlementError(
                "invalid_actor", "an identified administrator is required")
        ph = self._AUTH_PLACEHOLDER
        when = settled_at or datetime.now(timezone.utc).isoformat(
            timespec="microseconds")
        with self.privileged_transaction():
            row = self._auth_read_one(
                f"SELECT {_BUDGET_COLUMNS} FROM discovery_jobs "
                f"WHERE run_id={ph}", (str(run_id),))
            if row is None:
                raise ReservationSettlementError(
                    "not_found", f"unknown discovery job {run_id!r}")
            if row.get("completed_at"):
                raise ReservationSettlementError(
                    "already_finished",
                    f"discovery job {run_id!r} is already finished "
                    f"({row.get('status')}); only unfinished reservations "
                    "can be settled")
            reserved = int(row.get("queries_run") or 0)
            if actual_requests > reserved:
                raise ReservationSettlementError(
                    "invalid_count",
                    f"actual_requests {actual_requests} exceeds the "
                    f"reservation of {reserved}; a run cannot issue more "
                    "than it reserved, so verify the count and the run id")
            changed = self._auth_write(
                f"UPDATE discovery_jobs SET status={ph}, queries_run={ph}, "
                f"completed_at={ph} WHERE run_id={ph} AND (completed_at IS NULL OR completed_at = '')",
                (SETTLED_STATUS, actual_requests, when, str(run_id)))
            if changed != 1:
                raise ReservationSettlementError(
                    "already_finished",
                    f"discovery job {run_id!r} finished concurrently")
            record = {
                "settlement_id": "rst_" + uuid.uuid4().hex[:24],
                "run_id": str(run_id),
                "organization_type": str(row.get("organization_type") or ""),
                "prior_status": str(row.get("status") or ""),
                "started_at": str(row.get("started_at") or ""),
                "reserved_requests": reserved,
                "actual_requests": actual_requests,
                "actor_id": (actor or {}).get("user_id"),
                "actor_email": email,
                "reason": reason.strip(),
                "settled_at": when,
            }
            cols = list(record)
            self._auth_write(
                f"INSERT INTO discovery_reservation_settlements "
                f"({', '.join(cols)}) VALUES ({', '.join([ph] * len(cols))})",
                tuple(record[c] for c in cols))
            self.record_admin_audit(
                actor, "discovery.reservation.settle", "discovery_jobs",
                str(run_id),
                {"status": record["prior_status"],
                 "reserved_requests": reserved, "completed_at": None},
                {"status": SETTLED_STATUS, "actual_requests": actual_requests,
                 "completed_at": when, "reason": record["reason"],
                 "settlement_id": record["settlement_id"]})
        return record

    # -- SerpAPI key cutovers -------------------------------------------------
    # discovery_jobs is never touched: the budget excludes older usage when it
    # reads (:func:`discovery.serpapi_budget.compute_state`).

    def note_serpapi_key_first_seen(self, key_fingerprint: str, *,
                                    seen_at: datetime | None = None) -> None:
        """Remember when a backend first ran with this key. Only the first
        call per key has any effect."""
        ph = self._AUTH_PLACEHOLDER
        self._auth_write(
            "INSERT INTO serpapi_key_first_seen (key_fingerprint, "
            f"first_seen_at) VALUES ({ph}, {ph}) "
            "ON CONFLICT (key_fingerprint) DO NOTHING",
            (key_fingerprint,
             _utc_stamp(seen_at or datetime.now(timezone.utc))))

    def serpapi_key_first_seen(self, key_fingerprint: str) -> str | None:
        ph = self._AUTH_PLACEHOLDER
        row = self._auth_read_one(
            "SELECT first_seen_at FROM serpapi_key_first_seen "
            f"WHERE key_fingerprint={ph}", (key_fingerprint,))
        return row["first_seen_at"] if row else None

    def list_serpapi_key_cutovers(self, limit: int = 50) -> list[dict]:
        """Recorded key cutovers, newest first (append-only)."""
        ph = self._AUTH_PLACEHOLDER
        return self._auth_read_all(
            "SELECT * FROM serpapi_key_cutovers "
            f"ORDER BY cutover_at DESC LIMIT {ph}", (int(limit),))

    def latest_serpapi_key_cutover(self) -> dict | None:
        rows = self.list_serpapi_key_cutovers(limit=1)
        return rows[0] if rows else None

    def record_serpapi_key_cutover(self, *, cutover_at: datetime,
                                   key_fingerprint: str, searches_left: int,
                                   plan_allowance: int | None,
                                   renewal_date: str | None, checked_at: str,
                                   reason: str, actor: dict,
                                   late_reason: str | None = None) -> dict:
        """Record ONE key rotation. Never called automatically.

        The cutover row and its admin audit row commit together or not at
        all. Refused: a future time, a time not after the previous cutover,
        a key that already had a cutover, any reason that looks like it
        contains a credential, and a time later than this key was first seen
        running (or no such evidence) without its own ``late_reason``.
        """
        now = datetime.now(timezone.utc)
        if not isinstance(cutover_at, datetime) or cutover_at.tzinfo is None:
            raise KeyCutoverError(
                "invalid_time", "cutover_at needs an explicit UTC offset")
        if cutover_at > now:
            raise KeyCutoverError("invalid_time",
                                  "cutover_at cannot be in the future")
        if (not isinstance(key_fingerprint, str)
                or not _FINGERPRINT.fullmatch(key_fingerprint)):
            raise KeyCutoverError(
                "invalid_key", "key_fingerprint must be 12 hex characters")
        if (not isinstance(searches_left, int)
                or isinstance(searches_left, bool) or searches_left < 0):
            raise KeyCutoverError(
                "invalid_allowance", "a verified remaining count is required")
        if not isinstance(reason, str) or not reason.strip():
            raise KeyCutoverError("invalid_reason", "a reason is required")
        late_reason = str(late_reason or "").strip()
        if _SECRET_LIKE.search(reason) or _SECRET_LIKE.search(late_reason):
            raise KeyCutoverError(
                "invalid_reason", "the reason looks like it contains a key or "
                "token; describe the rotation without it")
        email = str((actor or {}).get("email") or "").strip()
        if not email:
            raise KeyCutoverError(
                "invalid_actor", "an identified administrator is required")
        record = {
            "cutover_id": "kco_" + uuid.uuid4().hex[:24],
            "cutover_at": _utc_stamp(cutover_at),
            "key_fingerprint": key_fingerprint,
            "account_searches_left": searches_left,
            "account_plan_allowance": plan_allowance,
            "account_renewal_date": renewal_date,
            "account_checked_at": str(checked_at),
            "actor_id": (actor or {}).get("user_id"),
            "actor_email": email,
            "reason": reason.strip(),
            "recorded_at": _utc_stamp(now),
            "key_first_seen_at": None,
            "late_reason": None,
        }
        ph = self._AUTH_PLACEHOLDER
        with self.privileged_transaction():
            if self._auth_read_one(
                    "SELECT cutover_id FROM serpapi_key_cutovers "
                    f"WHERE key_fingerprint={ph}", (key_fingerprint,)):
                raise KeyCutoverError(
                    "key_already_used", "this key already had its cutover; a "
                    "new one needs a newly rotated key")
            previous = self.latest_serpapi_key_cutover()
            if previous and record["cutover_at"] <= previous["cutover_at"]:
                raise KeyCutoverError(
                    "not_after_previous", "cutover_at must be later than the "
                    f"previous cutover ({previous['cutover_at']})")
            seen = self.serpapi_key_first_seen(key_fingerprint)
            record["key_first_seen_at"] = seen
            if seen is None or record["cutover_at"] > seen:
                if not late_reason:
                    raise KeyCutoverError(
                        "late_reason_required",
                        "cutover_at is later than this key was first seen "
                        f"running ({seen or 'never recorded'}), so searches "
                        "it already made would not be counted; use that time, "
                        "or explain in late_reason")
                record["late_reason"] = late_reason
            cols = list(record)
            self._auth_write(
                f"INSERT INTO serpapi_key_cutovers ({', '.join(cols)}) "
                f"VALUES ({', '.join([ph] * len(cols))})",
                tuple(record[c] for c in cols))
            self.record_admin_audit(
                actor, "serpapi.key_cutover", "serpapi_key_cutovers",
                record["cutover_id"],
                {"cutover_id": previous["cutover_id"],
                 "cutover_at": previous["cutover_at"],
                 "key_fingerprint": previous["key_fingerprint"]}
                if previous else None, record)
        return record
