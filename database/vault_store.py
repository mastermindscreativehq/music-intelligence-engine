"""Shared storage operations for plans, vault visibility, and requests."""
from __future__ import annotations
import json
import os
import uuid
from discovery.models import utc_now_iso

class VaultStoreMixin:
    _VAULT_TABLES = {"stations": ("stations", "identity_key"), "djs": ("djs", "dj_id"), "industry_targets": ("industry_targets", "target_id")}

    def vault_list(self, category, user, limit, offset=0, filters=None):
        table, key = self._VAULT_TABLES[category]
        if category == "stations" and getattr(self, "_is_postgres", False): table = "organizations"
        filters = filters or {}
        clauses, params = [], []
        if user and user.get("is_admin"):
            pass
        elif user and user.get("plan") in ("pro", "label"):
            clauses.append("(visibility_tier IN (%s, %s) OR assigned_user_id=%s)"); params += ["free_pool", "pro_pool", user["user_id"]]
        else:
            clauses.append("(visibility_tier=%s OR assigned_user_id=%s)"); params += ["free_pool", user["user_id"] if user else ""]
        if filters.get("category") and category == "industry_targets": clauses.append("category=%s"); params.append(filters["category"])
        if filters.get("country"): clauses.append("UPPER(COALESCE(country,''))=UPPER(%s)"); params.append(filters["country"])
        if filters.get("q"): clauses.append("LOWER(COALESCE(name,'')) LIKE LOWER(%s)"); params.append("%" + str(filters["q"]) + "%")
        if filters.get("genre"): clauses.append("LOWER(COALESCE(CAST(genres AS TEXT),'')) LIKE LOWER(%s)"); params.append("%" + str(filters["genre"]) + "%")
        if filters.get("format"): clauses.append("LOWER(COALESCE(CAST(formats AS TEXT),'')) LIKE LOWER(%s)"); params.append("%" + str(filters["format"]) + "%")
        if filters.get("station_type"): clauses.append("LOWER(COALESCE(station_type,'')) LIKE LOWER(%s)"); params.append("%" + str(filters["station_type"]) + "%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        ph = self._AUTH_PLACEHOLDER
        where = where.replace("%s", ph)
        with self._lock:
            rows = self._auth_read_all(f"SELECT * FROM {table}{where} ORDER BY {key} LIMIT {ph} OFFSET {ph}", (*params, int(limit), int(offset)))
            total = self._auth_read_one(f"SELECT COUNT(*) AS n FROM {table}{where}", params)["n"]
            vault_where = "visibility_tier='vault_only'"
            if clauses: vault_where += " AND " + " AND ".join(clauses)
            vault_where = vault_where.replace("%s", ph)
            more = self._auth_read_one(f"SELECT COUNT(*) AS n FROM {table} WHERE {vault_where}", params)["n"]
        for row in rows:
            for col in ("classification_evidence","formats","genres","genre_evidence","social_urls","source_urls","confidence_reasons","raw_metadata","verification"):
                if isinstance(row.get(col), str):
                    try: row[col] = json.loads(row[col])
                    except (TypeError, ValueError): pass
            row["visibility_tier"] = row.get("visibility_tier", "vault_only")
        return rows, int(total), int(more)

    def _vault_table(self, category):
        table, key = self._VAULT_TABLES[category]
        if category == "stations" and getattr(self, "_is_postgres", False): table = "organizations"
        return table, key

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
        """How many records *scope* cannot see (0 for an unrestricted scope)."""
        from auth.entitlements import scope_sql
        clause = scope_sql(scope, self._AUTH_PLACEHOLDER)
        if clause is None:
            return 0
        table, _key = self._vault_table(category)
        sql, params = clause
        row = self._auth_read_one(f"SELECT COUNT(*) AS n FROM {table} WHERE NOT {sql}", params)
        return int(row["n"]) if row else 0

    def vault_release(self, category, target_ids, visibility_tier=None, assigned_user_id=None):
        table, key = self._VAULT_TABLES[category]
        if category == "stations" and getattr(self, "_is_postgres", False): table = "organizations"
        sets, values = [], []
        if visibility_tier is not None: sets.append(f"visibility_tier={self._AUTH_PLACEHOLDER}"); values.append(visibility_tier)
        if assigned_user_id is not None: sets.append(f"assigned_user_id={self._AUTH_PLACEHOLDER}"); values.append(assigned_user_id)
        if not sets: raise ValueError("visibility_tier or assigned_user_id is required")
        ph = self._AUTH_PLACEHOLDER
        marks = ",".join([ph] * len(target_ids))
        return self._auth_write(f"UPDATE {table} SET {', '.join(sets)} WHERE {key} IN ({marks})", (*values, *target_ids))

    def vault_users(self):
        return self._auth_read_all("SELECT user_id,email,is_admin,plan,station_limit,dj_limit,industry_target_limit FROM users ORDER BY email")

    def vault_update_user(self, user_id, payload):
        allowed = {"plan", "is_admin", "station_limit", "dj_limit", "industry_target_limit"}
        values = {k: payload[k] for k in allowed if k in payload}
        if "plan" in values:
            defaults = {"free": 100, "pro": 1000, "label": 10000}[values["plan"]]
            for k in ("station_limit", "dj_limit", "industry_target_limit"): values.setdefault(k, defaults)
        if not values: return self.auth_get_user_by_id(user_id)
        sets = ", ".join(f"{k}={self._AUTH_PLACEHOLDER}" for k in values)
        self._auth_write(f"UPDATE users SET {sets}, updated_at={self._AUTH_PLACEHOLDER} WHERE user_id={self._AUTH_PLACEHOLDER}", (*values.values(), utc_now_iso(), user_id))
        return self.auth_get_user_by_id(user_id)

    def create_discovery_request(self, user, payload):
        now = utc_now_iso(); row = {"request_id": "req_" + uuid.uuid4().hex[:24], "user_id": user["user_id"], "user_email": user["email"], "category": payload["category"], "genre": payload.get("genre"), "region": payload.get("region"), "notes": payload.get("notes"), "status": "pending", "admin_notes": None, "created_at": now, "updated_at": now}
        ph = self._AUTH_PLACEHOLDER
        self._auth_write("INSERT INTO discovery_requests (request_id,user_id,user_email,category,genre,region,notes,status,admin_notes,created_at,updated_at) VALUES (" + ",".join([ph]*11) + ")", tuple(row.values()))
        return row

    def list_discovery_requests(self, user):
        if user.get("is_admin"): return self._auth_read_all("SELECT * FROM discovery_requests ORDER BY created_at DESC")
        return self._auth_read_all(f"SELECT * FROM discovery_requests WHERE user_id={self._AUTH_PLACEHOLDER} ORDER BY created_at DESC", (user["user_id"],))

    def update_discovery_request(self, request_id, payload):
        allowed = {"status", "admin_notes"}; values = {k: payload[k] for k in allowed if k in payload}
        if not values: raise ValueError("status or admin_notes is required")
        sets = ", ".join(f"{k}={self._AUTH_PLACEHOLDER}" for k in values)
        self._auth_write(f"UPDATE discovery_requests SET {sets}, updated_at={self._AUTH_PLACEHOLDER} WHERE request_id={self._AUTH_PLACEHOLDER}", (*values.values(), utc_now_iso(), request_id))
        return self._auth_read_one(f"SELECT * FROM discovery_requests WHERE request_id={self._AUTH_PLACEHOLDER}", (request_id,))
