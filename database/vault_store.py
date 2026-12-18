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
