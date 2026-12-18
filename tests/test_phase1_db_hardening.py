"""Production hardening: migration 0021 and session-token digests.

1. Migration 0021 (static checks always; live checks need MIE_TEST_PG_DSN
   pointing at a DISPOSABLE database). Live checks run on a fresh schema that
   first receives Supabase's grants (anon / authenticated / service_role,
   when those roles exist), then all migrations, so they prove 0021 locks
   down exactly what Supabase would have exposed.
2. Session tokens are stored as digests. Legacy raw rows keep working and
   are upgraded on use, and a stored digest is never accepted as a token.
   Runs on SQLite always and on PostgreSQL when the live DSN is set.
3. The operator script that converts remaining raw rows.
4. The test-database guard refuses hosted databases.
"""
from __future__ import annotations

import io
import os
import re
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from auth.service import AuthService
from backend.app import create_app
from backend.routes import dispatch
from database.auth_store import SESSION_DIGEST_PREFIX, session_token_digest
from database.schema_migrations import MIGRATIONS_DIR, load_pg_migrations
from database.service import PersistenceService
from tests._db_safety import SKIP_REASON, is_hosted_dsn, pg_test_dsn
from tests.test_phase1_risk_fixes import API_ROLES, supabase_like_schema

MIGRATION_0021 = MIGRATIONS_DIR / "0021_production_database_hardening.sql"


def _code(sql: str) -> str:
    return "\n".join(l for l in sql.splitlines() if not l.strip().startswith("--"))


# ---------------------------------------------------------------------------
# 1a. Migration 0021: static
# ---------------------------------------------------------------------------

class Migration0021Static(unittest.TestCase):

    def setUp(self):
        self.code = _code(MIGRATION_0021.read_text(encoding="utf-8"))
        self.upper = self.code.upper()

    def test_loaded_in_order(self):
        versions = [v for v, _f, _s in load_pg_migrations()]
        self.assertEqual(versions, list(range(1, len(versions) + 1)))
        self.assertIn(21, versions)

    def test_never_forces_rls_or_touches_data_tables_or_policies(self):
        for pattern in (r"FORCE\s+ROW\s+LEVEL", r"\bDROP\s+(TABLE|COLUMN|POLICY|SCHEMA)",
                        r"\bDELETE\s+FROM\b", r"\bUPDATE\s+\w+\s+SET\b", r"\bINSERT\s+INTO\b",
                        r"\bTRUNCATE\s+(TABLE\s+)?\w", r"\bCREATE\s+POLICY\b",
                        r"\bGRANT\s+(?!.*\bFROM\b)", r"\bDISABLE\s+ROW\s+LEVEL"):
            with self.subTest(pattern=pattern):
                self.assertNotRegex(self.upper, pattern)

    def test_only_owned_tables_are_altered_and_roles_are_guarded(self):
        self.assertIn("pg_has_role(current_user, c.relowner, 'USAGE')", self.code)
        self.assertIn("ENABLE ROW LEVEL SECURITY", self.code)
        self.assertIn("WHERE r.rolname IN ('anon', 'authenticated', 'service_role')", self.code)
        self.assertIn("pg_has_role(current_user, p.proowner, 'USAGE')", self.code)
        self.assertIn("pg_has_role(current_user, n.nspowner, 'USAGE')", self.code)
        # A schema-wide REVOKE fails on any object the caller holds no
        # privilege on, which would abort the migration and the startup.
        self.assertNotRegex(self.code.upper(), r"\bON\s+ALL\s+(TABLES|SEQUENCES|FUNCTIONS)\s+IN\s+SCHEMA")

    def test_targets_the_migration_schema_and_default_privileges(self):
        self.assertIn("current_schema()", self.code)
        self.assertNotRegex(self.code, r"\bpublic\.")
        for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
            self.assertRegex(self.code, rf"ALTER DEFAULT PRIVILEGES IN SCHEMA %I '\s*'REVOKE ALL ON {kind}")

    def test_no_transaction_control_inside_the_file(self):
        # The runner owns the transaction; a COMMIT here would split it.
        self.assertNotRegex(self.upper, r"(?m)^\s*(BEGIN|COMMIT|ROLLBACK|START\s+TRANSACTION)\s*;")


# ---------------------------------------------------------------------------
# 1b. Migration 0021: live (disposable database only)
# ---------------------------------------------------------------------------

PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class Migration0021Live(unittest.TestCase):

    def setUp(self):
        import psycopg
        from psycopg.rows import dict_row

        from database.pg_store import PostgresStorage
        self.dsn = pg_test_dsn()
        self.schema = "p1hard_" + uuid.uuid4().hex[:12]
        self.admin = psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)
        self.addCleanup(self.admin.close)
        self.admin.execute(f'CREATE SCHEMA "{self.schema}"')
        self.addCleanup(lambda: self.admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
        tuple_admin = psycopg.connect(self.dsn, autocommit=True)
        try:
            self.roles = supabase_like_schema(tuple_admin, self.schema)
        finally:
            tuple_admin.close()
        self.admin.execute(f'SET search_path TO "{self.schema}"')
        self.storage = PostgresStorage(dsn=self.dsn, search_path=self.schema)
        self.addCleanup(self.storage.close)

    # -- helpers -------------------------------------------------------------

    def _tables(self):
        return self.admin.execute(
            "SELECT c.relname, c.relrowsecurity AS rls, c.relforcerowsecurity AS forced "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relkind IN ('r', 'p') ORDER BY 1",
            (self.schema,)).fetchall()

    def _sequences(self):
        return [r["relname"] for r in self.admin.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relkind = 'S'", (self.schema,)).fetchall()]

    def _rerun_0021(self):
        sql = MIGRATION_0021.read_text(encoding="utf-8")
        with self.storage._lock:
            self.storage._conn.execute(sql)
            self.storage._conn.commit()

    def _need_roles(self):
        if not self.roles:
            self.skipTest("anon/authenticated/service_role do not exist on this server")

    # -- RLS -----------------------------------------------------------------

    def test_migrations_reach_the_latest_version(self):
        self.assertEqual(self.storage.version, load_pg_migrations()[-1][0])
        names = [r["filename"] for r in self.admin.execute(
            "SELECT filename FROM schema_migrations ORDER BY version").fetchall()]
        self.assertIn("0021_production_database_hardening.sql", names)

    def test_every_table_has_rls_enabled_and_not_forced(self):
        tables = self._tables()
        self.assertGreaterEqual(len(tables), 28)
        for row in tables:
            with self.subTest(table=row["relname"]):
                self.assertEqual((row["rls"], row["forced"]), (True, False))
        names = {r["relname"] for r in tables}
        for sensitive in ("users", "user_sessions", "user_google_accounts", "oauth_state",
                          "oauth_handoff", "djs", "organizations", "industry_targets",
                          "outreach_messages", "admin_audit_log", "schema_migrations"):
            self.assertIn(sensitive, names)

    # -- privileges ------------------------------------------------------------

    def test_api_roles_hold_no_table_or_sequence_privilege(self):
        self._need_roles()
        tables = [r["relname"] for r in self._tables()]
        sequences = self._sequences()
        self.assertTrue(sequences, "expected serial/identity sequences")
        for role in self.roles + ["public"]:
            for table in tables:
                for priv in PRIVILEGES:
                    with self.subTest(role=role, table=table, privilege=priv):
                        self.assertFalse(self.admin.execute(
                            "SELECT has_table_privilege(%s, %s, %s) AS ok",
                            (role, f'"{self.schema}"."{table}"', priv)).fetchone()["ok"])
            for seq in sequences:
                for priv in ("USAGE", "SELECT", "UPDATE"):
                    with self.subTest(role=role, sequence=seq, privilege=priv):
                        self.assertFalse(self.admin.execute(
                            "SELECT has_sequence_privilege(%s, %s, %s) AS ok",
                            (role, f'"{self.schema}"."{seq}"', priv)).fetchone()["ok"])

    def test_schema_usage_kept_create_denied(self):
        self._need_roles()
        for role in self.roles:
            row = self.admin.execute(
                "SELECT has_schema_privilege(%s, %s, 'USAGE') AS usage, "
                "has_schema_privilege(%s, %s, 'CREATE') AS create",
                (role, self.schema, role, self.schema)).fetchone()
            self.assertEqual((row["usage"], row["create"]), (True, False), role)

    def test_default_privileges_no_longer_grant_the_api_roles(self):
        self._need_roles()
        acls = [r["acl"] for r in self.admin.execute(
            "SELECT d.defaclacl::text AS acl FROM pg_default_acl d "
            "JOIN pg_namespace n ON n.oid = d.defaclnamespace WHERE n.nspname = %s",
            (self.schema,)).fetchall()]
        for acl in acls:
            for role in self.roles:
                self.assertNotRegex(acl, rf"\b{role}=", acl)

    def test_a_table_created_later_starts_with_no_api_grants(self):
        self._need_roles()
        with self.storage._lock:
            self.storage._conn.execute(
                "CREATE TABLE future_feature (id bigserial PRIMARY KEY, secret text)")
            self.storage._conn.commit()
        for role in self.roles:
            for priv in PRIVILEGES:
                self.assertFalse(self.admin.execute(
                    "SELECT has_table_privilege(%s, %s, %s) AS ok",
                    (role, f'"{self.schema}".future_feature', priv)).fetchone()["ok"])
            self.assertFalse(self.admin.execute(
                "SELECT has_sequence_privilege(%s, %s, 'USAGE') AS ok",
                (role, f'"{self.schema}".future_feature_id_seq')).fetchone()["ok"])

    def test_api_roles_cannot_read_or_write_protected_tables(self):
        self._need_roles()
        AuthService(self.storage).create_user("victim@example.org")
        for role in ("anon", "authenticated"):
            if role not in self.roles:
                continue
            for table in ("users", "user_sessions", "user_google_accounts", "djs", "organizations"):
                with self.subTest(role=role, table=table):
                    import psycopg
                    with psycopg.connect(self.dsn) as conn:
                        conn.execute(f'SET search_path TO "{self.schema}"')
                        conn.execute(f'SET ROLE "{role}"')
                        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                            conn.execute(f"SELECT count(*) FROM {table}").fetchone()
                        conn.rollback()

    def test_rls_still_hides_rows_if_a_grant_is_ever_added_back(self):
        self._need_roles()
        import psycopg
        AuthService(self.storage).create_user("victim@example.org")
        with psycopg.connect(self.dsn) as conn:
            conn.execute(f'SET search_path TO "{self.schema}"')
            conn.execute("GRANT SELECT, INSERT ON users TO authenticated")
            conn.execute("SET ROLE authenticated")
            self.assertEqual(conn.execute("SELECT count(*) FROM users").fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("INSERT INTO users (user_id, email, created_at, updated_at) "
                             "VALUES ('u_x', 'x@example.org', 'x', 'x')")
            conn.rollback()   # the GRANT is rolled back too

    # -- safety ---------------------------------------------------------------

    def test_rerun_is_idempotent_and_preserves_data_and_policies(self):
        auth = AuthService(self.storage)
        user = auth.create_user("keep@example.org")
        auth.create_session(user["user_id"])
        with self.storage._lock:
            self.storage._conn.execute(
                "CREATE POLICY keep_me ON djs FOR SELECT TO PUBLIC USING (false)")
            self.storage._conn.commit()

        def snapshot():
            counts = {r["relname"]: self.admin.execute(
                f'SELECT count(*) AS n FROM "{r["relname"]}"').fetchone()["n"]
                for r in self._tables()}
            policies = self.admin.execute(
                "SELECT tablename, policyname, cmd, qual FROM pg_policies "
                "WHERE schemaname = %s ORDER BY 1, 2", (self.schema,)).fetchall()
            users = self.admin.execute(
                "SELECT user_id, email, plan, is_admin FROM users ORDER BY 1").fetchall()
            return counts, policies, users, self._tables()

        before = snapshot()
        self._rerun_0021()
        self._rerun_0021()
        after = snapshot()
        self.assertEqual(before, after)
        self.assertEqual([p["policyname"] for p in after[1]], ["keep_me"])

    def test_backend_owner_keeps_full_access(self):
        auth = AuthService(self.storage)
        user = auth.create_user("owner-check@example.org")
        token = auth.create_session(user["user_id"])["session_token"]
        self.assertEqual(auth.get_session(token)["user_id"], user["user_id"])
        self.storage.vault_update_user(user["user_id"], {"plan": "label"})
        self.assertEqual(auth.get_user_by_id(user["user_id"])["plan"], "label")
        self.storage.record_admin_audit({"user_id": user["user_id"], "email": "o@x.org"},
                                        "user.update", "user", user["user_id"], None, None)
        self.assertEqual(self.admin.execute(
            "SELECT count(*) AS n FROM admin_audit_log").fetchone()["n"], 1)
        auth.revoke_session(token)
        self.assertIsNone(auth.get_session(token))


# ---------------------------------------------------------------------------
# 2. Session-token digests
# ---------------------------------------------------------------------------

def _iso(delta_days=0):
    return (datetime.now(timezone.utc) + timedelta(days=delta_days)).isoformat()


class _SessionStoreCases:
    """Run on any storage; subclasses provide ``self.storage`` and ``stored()``."""

    def _user(self):
        return AuthService(self.storage).create_user(f"s-{uuid.uuid4().hex[:8]}@example.org")

    def _insert_raw(self, token, user_id, *, expires_days=30, revoked=False):
        """A row as written before digests existed (raw token)."""
        ph = self.storage._AUTH_PLACEHOLDER
        self.storage._auth_write(
            "INSERT INTO user_sessions (session_token, user_id, created_at, expires_at, revoked_at) "
            f"VALUES ({ph}, {ph}, {ph}, {ph}, {ph})",
            (token, user_id, _iso(), _iso(expires_days), _iso() if revoked else None))

    def test_new_sessions_store_only_a_digest(self):
        auth = AuthService(self.storage)
        token = auth.create_session(self._user()["user_id"])["session_token"]
        self.assertRegex(token, r"^[0-9a-f]{64}$")
        stored = self.stored()
        self.assertIn(session_token_digest(token), stored)
        self.assertNotIn(token, stored)
        self.assertTrue(all(v.startswith(SESSION_DIGEST_PREFIX) for v in stored))
        self.assertEqual(auth.get_session(token)["session_token"], session_token_digest(token))

    def test_a_stored_digest_is_not_a_usable_token(self):
        auth = AuthService(self.storage)
        token = auth.create_session(self._user()["user_id"])["session_token"]
        digest = session_token_digest(token)
        self.assertIsNone(auth.get_session(digest))
        self.assertIsNone(auth.get_session(digest[len(SESSION_DIGEST_PREFIX):] + "x"))
        auth.revoke_session(digest)                    # cannot revoke by digest either
        self.assertIsNotNone(auth.get_session(token))
        for bad in ("", None, SESSION_DIGEST_PREFIX):
            self.assertIsNone(auth.get_session(bad))

    def test_revocation_and_expiry(self):
        auth = AuthService(self.storage)
        token = auth.create_session(self._user()["user_id"])["session_token"]
        auth.revoke_session(token)
        self.assertIsNone(auth.get_session(token))

    def test_legacy_raw_session_keeps_working_and_is_upgraded_on_use(self):
        user = self._user()
        token = uuid.uuid4().hex + uuid.uuid4().hex
        self._insert_raw(token, user["user_id"])
        self.assertIn(token, self.stored())
        auth = AuthService(self.storage)
        self.assertEqual(auth.get_session(token)["user_id"], user["user_id"])
        self.assertNotIn(token, self.stored())
        self.assertIn(session_token_digest(token), self.stored())
        self.assertEqual(auth.get_session(token)["user_id"], user["user_id"])

    def test_legacy_revoked_or_expired_rows_stay_invalid(self):
        user = self._user()
        revoked, expired = (uuid.uuid4().hex * 2, uuid.uuid4().hex * 2)
        self._insert_raw(revoked, user["user_id"], revoked=True)
        self._insert_raw(expired, user["user_id"], expires_days=-1)
        auth = AuthService(self.storage)
        self.assertIsNone(auth.get_session(revoked))
        self.assertIsNone(auth.get_session(expired))

    def test_legacy_raw_session_can_be_revoked(self):
        user = self._user()
        token = uuid.uuid4().hex * 2
        self._insert_raw(token, user["user_id"])
        auth = AuthService(self.storage)
        auth.revoke_session(token)
        self.assertIsNone(auth.get_session(token))

    def test_bulk_conversion_keeps_sessions_valid_and_is_idempotent(self):
        user = self._user()
        tokens = [uuid.uuid4().hex * 2 for _ in range(3)]
        for token in tokens:
            self._insert_raw(token, user["user_id"])
        new = AuthService(self.storage).create_session(user["user_id"])["session_token"]
        self.assertEqual(self.storage.auth_count_legacy_sessions(), 3)
        self.assertEqual(self.storage.auth_hash_legacy_sessions(), 3)
        self.assertEqual(self.storage.auth_count_legacy_sessions(), 0)
        self.assertEqual(self.storage.auth_hash_legacy_sessions(), 0)
        auth = AuthService(self.storage)
        for token in tokens + [new]:
            self.assertEqual(auth.get_session(token)["user_id"], user["user_id"])
        self.assertTrue(all(v.startswith(SESSION_DIGEST_PREFIX) for v in self.stored()))


class SqliteSessionDigests(_SessionStoreCases, unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "s.sqlite")
        self.storage = PersistenceService(self.db)
        self.addCleanup(lambda: self.storage.close())   # the CURRENT store

    def stored(self):
        return [r["session_token"] for r in self.storage._auth_read_all(
            "SELECT session_token FROM user_sessions")]

    def test_both_servers_accept_the_token_and_refuse_the_digest(self):
        auth = AuthService(self.storage)
        user = self._user()
        token = auth.create_session(user["user_id"])["session_token"]
        client = TestClient(create_app(self.storage), raise_server_exceptions=False)
        for bearer, ok in ((token, True), (session_token_digest(token), False)):
            with self.subTest(bearer=bearer[:12], server="fastapi"):
                r = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {bearer}"})
                self.assertEqual(r.status_code == 200 and bool((r.json().get("data") or {}).get("user")) , ok, r.text)
            with self.subTest(bearer=bearer[:12], server="stdlib"):
                status, body = dispatch(self.storage, "GET", "/api/v1/auth/me", {}, None,
                                        headers={"Authorization": f"Bearer {bearer}"})
                self.assertEqual(status == 200 and bool((body.get("data") or {}).get("user")), ok, body)

    def test_operator_script_dry_run_then_apply(self):
        from scripts import hash_legacy_sessions as script
        user = self._user()
        token = uuid.uuid4().hex * 2
        self._insert_raw(token, user["user_id"])
        self.storage.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(script.main(["--db", self.db]), 0)
        self.assertIn("sessions still holding a raw token: 1", out.getvalue())
        self.assertIn("dry run: nothing written", out.getvalue())
        self.assertNotIn(token, out.getvalue())
        self.storage = PersistenceService(self.db)
        self.assertEqual(self.storage.auth_count_legacy_sessions(), 1)
        self.storage.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(script.main(["--db", self.db, "--apply"]), 0)
        self.assertIn("converted: 1; still raw: 0", out.getvalue())
        self.assertNotIn(token, out.getvalue())
        self.assertNotIn(session_token_digest(token), out.getvalue())
        self.storage = PersistenceService(self.db)
        self.assertEqual(AuthService(self.storage).get_session(token)["user_id"], user["user_id"])


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class LivePgSessionDigests(_SessionStoreCases, unittest.TestCase):

    def setUp(self):
        import psycopg

        from database.pg_store import PostgresStorage
        self.dsn = pg_test_dsn()
        self.schema = "p1sess_" + uuid.uuid4().hex[:12]
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            admin.execute(f'CREATE SCHEMA "{self.schema}"')
            supabase_like_schema(admin, self.schema)
        self.addCleanup(self._drop)
        self.storage = PostgresStorage(dsn=self.dsn, search_path=self.schema)
        self.addCleanup(self.storage.close)

    def _drop(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    def stored(self):
        return [r["session_token"] for r in self.storage._auth_read_all(
            "SELECT session_token FROM user_sessions")]

    def test_operator_script_refuses_while_migrations_are_pending(self):
        from scripts import hash_legacy_sessions as script
        with self.storage._lock:
            self.storage._conn.execute(
                "DELETE FROM schema_migrations WHERE version = (SELECT max(version) FROM schema_migrations)")
            self.storage._conn.commit()
        dsn = self.dsn + ("&" if "?" in self.dsn else "?") + f"options=-csearch_path%3D{self.schema}"
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(script.main(["--dsn", dsn]), 2)
        self.assertIn("refusing: 1 migration(s) pending", out.getvalue())


# ---------------------------------------------------------------------------
# 4. Test-database guard
# ---------------------------------------------------------------------------

class HostedDatabasesAreNeverTestTargets(unittest.TestCase):

    def test_hosted_hosts_are_refused(self):
        for dsn in ("postgresql://u:p@db.abcdefghijklmnopqrst.supabase.co:5432/postgres",
                    "postgresql://u:p@aws-0-us-east-1.pooler.supabase.com:5432/postgres",
                    "postgresql://u:p@monorail.proxy.rlwy.net:12345/railway",
                    "postgresql://u:p@postgres.railway.internal:5432/railway",
                    "host=db.x.supabase.co user=u dbname=postgres"):
            with self.subTest(dsn=dsn):
                self.assertTrue(is_hosted_dsn(dsn))
                env = dict(os.environ, MIE_TEST_PG_DSN=dsn)
                from unittest import mock
                with mock.patch.dict(os.environ, env):
                    self.assertIsNone(pg_test_dsn())

    def test_local_and_ci_hosts_are_allowed(self):
        for dsn in ("postgresql://u:p@127.0.0.1:55439/mie_tests",
                    "postgresql://u:p@localhost:5432/mie_tests"):
            self.assertFalse(is_hosted_dsn(dsn))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
