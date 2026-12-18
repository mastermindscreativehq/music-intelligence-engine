"""Phase 1 risk remediation: regression tests for the four risk areas.

1. Audit atomicity: a privileged change and its admin_audit_log row commit
   together or not at all, on SQLite (real database) and on PostgreSQL (an
   offline connection that reproduces psycopg 3.3.4 semantics, including
   ``with conn:`` committing AND closing the connection).
2. Plan caps: the per-category limit is a fixed entitlement window that no
   filter, search, sort, page or direct record URL can get past, on both
   servers (FastAPI and the stdlib dispatcher).
3. Migration 0020: RLS for the audit table, safe on Supabase and plain
   PostgreSQL (static checks; no migration is executed here).
4. Admin bootstrap: MIE_ADMIN_EMAILS behaviour with the fallback retained.

Offline: no network, no live database.
"""
from __future__ import annotations

import os
import re
import tempfile
import threading
import unittest
from unittest import mock

from auth import entitlements as ent
from backend import admin_ops, entitled_reads
from tests.test_entitlements_matrix import SERVERS, _Fixture


# ---------------------------------------------------------------------------
# 1a. Audit atomicity on SQLite (real database)
# ---------------------------------------------------------------------------

class _AuditFailure:
    """Ways the audit insert can fail inside the operation's transaction."""

    @staticmethod
    def raise_in_python(storage):
        return mock.patch.object(storage, "record_admin_audit",
                                 side_effect=RuntimeError("audit store down"))

    @staticmethod
    def drop_table(storage):
        # A genuine database error at INSERT time (table missing).
        storage._conn.execute("DROP TABLE admin_audit_log")
        storage._conn.commit()
        return mock.patch.object(storage, "_noop", create=True)


FAILURES = (("python", _AuditFailure.raise_in_python),
            ("database", _AuditFailure.drop_table))


class SqliteAuditAtomicity(_Fixture):

    def _admin(self):
        return self.users["admin"]

    def _fails(self, fn):
        with self.assertRaises(Exception):
            fn()

    def _each_failure(self, body):
        """Run *body(failure)* once per failure mode, each on a fresh database."""
        for name, failure in FAILURES:
            with self.subTest(failure=name):
                self.setUp()
                body(failure)

    def test_user_update_rolls_back_when_audit_fails(self):
        def body(failure):
            uid = self.users["pro"]["user_id"]
            with failure(self.storage):
                self._fails(lambda: admin_ops.update_user(
                    self.storage, self._admin(), uid,
                    {"plan": "label", "dj_limit": 7}))
            row = self.storage.auth_get_user_by_id(uid)
            self.assertEqual(row["plan"], "pro")
            self.assertNotEqual(row["dj_limit"], 7)
        self._each_failure(body)

    def test_vault_release_rolls_back_when_audit_fails(self):
        def body(failure):
            vault_dj = self.dj["vault"]
            with failure(self.storage):
                self._fails(lambda: admin_ops.vault_release(
                    self.storage, self._admin(),
                    {"category": "djs", "target_ids": [vault_dj],
                     "visibility_tier": "pro_pool",
                     "assigned_user_id": self.users["label"]["user_id"]}))
            state = self.storage.vault_record_states("djs", [vault_dj])[vault_dj]
            self.assertEqual(state["visibility_tier"], "vault_only")
            self.assertIsNone(state["assigned_user_id"])
        self._each_failure(body)

    def _request(self):
        return self.storage.create_discovery_request(
            self.users["pro"], {"category": "dj", "genre": "house"})

    def test_request_update_rolls_back_when_audit_fails(self):
        def body(failure):
            request = self._request()
            with failure(self.storage):
                self._fails(lambda: admin_ops.update_request(
                    self.storage, self._admin(), request["request_id"],
                    {"status": "declined", "admin_notes": "no"}))
            row = self.storage.get_discovery_request(request["request_id"])
            self.assertEqual(row["status"], "pending")
            self.assertIsNone(row["admin_notes"])
        self._each_failure(body)

    def test_fulfil_rolls_back_assignment_and_status_when_audit_fails(self):
        def body(failure):
            request = self._request()
            vault_dj = self.dj["vault"]
            with failure(self.storage):
                self._fails(lambda: admin_ops.fulfil_request(
                    self.storage, self._admin(), request["request_id"],
                    {"target_ids": [vault_dj]}))
            self.assertEqual(self.storage.get_discovery_request(
                request["request_id"])["status"], "pending")
            self.assertIsNone(self.storage.vault_record_states(
                "djs", [vault_dj])[vault_dj]["assigned_user_id"])
        self._each_failure(body)

    def test_deletes_roll_back_when_audit_fails(self):
        def body(failure):
            dj_id, target_id = self.dj["vault"], self.target["vault"]
            with failure(self.storage):
                self._fails(lambda: admin_ops.delete_record(
                    self.storage, self._admin(), "djs", dj_id, {"dj_id": dj_id}))
                self._fails(lambda: admin_ops.delete_record(
                    self.storage, self._admin(), "industry_targets", target_id,
                    {"target_id": target_id}))
            self.assertIsNotNone(self.storage.record_visibility("djs", dj_id))
            self.assertIsNotNone(self.storage.get_industry_target(target_id))
            # Channels did not cascade away either.
            self.assertTrue(self.storage.get_industry_target_channels(target_id))
        self._each_failure(body)

    def test_delete_routes_fail_closed_on_both_servers(self):
        for server in SERVERS:
            with self.subTest(server=server):
                dj_id = self.dj["free"]
                with _AuditFailure.raise_in_python(self.storage):
                    try:
                        status, _body = self.call(server, "admin", "DELETE",
                                                  f"/api/v1/djs/{dj_id}")
                    except RuntimeError:
                        # The stdlib dispatcher re-raises unexpected errors;
                        # its HTTP server wrapper answers 500.
                        status = 500
                self.assertGreaterEqual(status, 500)
                self.assertIsNotNone(self.storage.record_visibility("djs", dj_id))

    def test_success_commits_change_and_audit_row_together(self):
        dj_id = self.dj["vault"]
        admin_ops.delete_record(self.storage, self._admin(), "djs", dj_id,
                                {"dj_id": dj_id})
        self.assertIsNone(self.storage.record_visibility("djs", dj_id))
        entries, _ = self.storage.list_admin_audit(action="record.delete")
        self.assertEqual(entries[0]["target_id"], dj_id)
        # Committed: a second connection to the same file sees both.
        import sqlite3
        other = sqlite3.connect(self.storage.db_path)
        try:
            self.assertEqual(other.execute(
                "SELECT COUNT(*) FROM djs WHERE dj_id=?", (dj_id,)).fetchone()[0], 0)
            self.assertEqual(other.execute(
                "SELECT COUNT(*) FROM admin_audit_log WHERE target_id=?",
                (dj_id,)).fetchone()[0], 1)
        finally:
            other.close()

    def test_connection_is_usable_after_a_rollback(self):
        uid = self.users["pro"]["user_id"]
        with _AuditFailure.raise_in_python(self.storage):
            self._fails(lambda: admin_ops.update_user(
                self.storage, self._admin(), uid, {"plan": "label"}))
        self.assertFalse(self.storage._conn.in_transaction)
        admin_ops.update_user(self.storage, self._admin(), uid, {"plan": "label"})
        self.assertEqual(self.storage.auth_get_user_by_id(uid)["plan"], "label")

    def test_nested_blocks_join_the_outer_transaction(self):
        uid = self.users["pro"]["user_id"]
        with self.assertRaises(RuntimeError):
            with self.storage.privileged_transaction():
                with self.storage.privileged_transaction():
                    self.storage.vault_update_user(uid, {"plan": "label"})
                raise RuntimeError("outer fails after inner finished")
        self.assertEqual(self.storage.auth_get_user_by_id(uid)["plan"], "pro")

    def test_other_threads_wait_for_the_transaction(self):
        uid = self.users["pro"]["user_id"]
        seen = []
        with self.storage.privileged_transaction():
            self.storage.vault_update_user(uid, {"plan": "label"})
            reader = threading.Thread(target=lambda: seen.append(
                self.storage.auth_get_user_by_id(uid)["plan"]))
            reader.start()
            reader.join(0.3)
            self.assertTrue(reader.is_alive(), "reader must block on the lock")
        reader.join(5)
        self.assertEqual(seen, ["label"])

    def test_discovery_launch_is_never_submitted_without_its_audit_row(self):
        submitted = []
        with _AuditFailure.raise_in_python(self.storage):
            self._fails(lambda: admin_ops.launch_discovery(
                self.storage, self._admin(),
                {"organization_type": "dj", "query": "house DJs"},
                lambda *args: submitted.append(args)))
        self.assertEqual(submitted, [])

    def test_failed_submit_is_recorded(self):
        def boom(*_args):
            raise RuntimeError("worker unavailable")
        with self.assertRaises(RuntimeError):
            admin_ops.launch_discovery(
                self.storage, self._admin(),
                {"organization_type": "dj", "query": "house DJs"}, boom)
        launch = self.storage.list_admin_audit(action="discovery.launch")[0]
        failed = self.storage.list_admin_audit(action="discovery.failed")[0]
        self.assertEqual(len(launch), 1)
        self.assertEqual(failed[0]["target_id"], launch[0]["target_id"])

    def test_request_quota_check_and_insert_share_one_transaction(self):
        pro = self.users["pro"]
        real_create = self.storage.create_discovery_request
        in_tx = []

        def create(*args, **kwargs):
            in_tx.append(self.storage._in_privileged_transaction())
            return real_create(*args, **kwargs)
        with mock.patch.dict(os.environ, {"MIE_REQUEST_QUOTA_PRO": "1"}), \
                mock.patch.object(self.storage, "create_discovery_request", create):
            admin_ops.create_request(self.storage, pro, {"category": "dj"})
            with self.assertRaises(admin_ops.OpError) as ctx:
                admin_ops.create_request(self.storage, pro, {"category": "dj"})
        self.assertEqual(in_tx, [True])
        self.assertEqual(ctx.exception.status, 429)


# ---------------------------------------------------------------------------
# 1b. Audit atomicity on PostgreSQL (offline psycopg-faithful connection)
# ---------------------------------------------------------------------------

class FakePgConn:
    """Transactional stand-in for a psycopg 3.3.4 Connection (autocommit off).

    Statements accumulate in an open transaction until ``commit()`` (one
    committed *batch*) or ``rollback()``/``close()`` (discarded). ``with
    conn:`` behaves exactly like psycopg's ``Connection.__exit__``: commit or
    roll back, then CLOSE. ``rows`` maps an SQL substring to the row a SELECT
    returns; ``fail_on`` makes any statement containing it raise.
    """

    def __init__(self, rows=None, fail_on=None):
        self.rows = rows or {}
        self.fail_on = fail_on
        self.pending, self.batches = [], []
        self.closed = False
        self.commits = self.rollbacks = self.context_entries = 0
        self.health_checks = 0
        self.rowcount = 0
        self._last = ""

    # cursor protocol (the store uses conn.execute and conn.cursor().execute)
    def cursor(self):
        return self

    def execute(self, sql, params=None):
        if self.closed:
            raise RuntimeError("the connection is closed")
        sql = " ".join(sql.split())
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError(f"simulated failure on: {self.fail_on}")
        if sql == "SELECT 1":
            self.health_checks += 1
        elif not sql.upper().startswith(("SELECT", "SHOW")):
            self.pending.append((sql, list(params or ())))
        self._last = sql
        self.rowcount = 1
        return self

    def _match(self):
        for needle, value in self.rows.items():
            if needle in self._last:
                return value
        return None

    def fetchone(self):
        value = self._match()
        if isinstance(value, list):
            value = value[0] if value else None
        return dict(value) if value is not None else None

    def fetchall(self):
        value = self._match()
        if value is None:
            return []
        return [dict(v) for v in (value if isinstance(value, list) else [value])]

    def commit(self):
        if self.closed:
            raise RuntimeError("the connection is closed")
        if self.pending:
            self.batches.append(list(self.pending))
        self.pending = []
        self.commits += 1

    def rollback(self):
        if self.closed:
            raise RuntimeError("the connection is closed")
        self.pending = []
        self.rollbacks += 1

    def close(self):
        self.pending = []          # closing discards an open transaction
        self.closed = True

    def __enter__(self):
        self.context_entries += 1
        return self

    def __exit__(self, exc_type, exc, tb):   # psycopg 3.3.4, verbatim logic
        if self.closed:
            return
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()

    def committed_sql(self):
        return [sql for batch in self.batches for sql, _ in batch]


def _pg_store(conn, owns=False, reconnects=None):
    from database.pg_store import PostgresStorage
    st = PostgresStorage.__new__(PostgresStorage)
    st._lock = threading.RLock()
    st._owns_conn = owns
    st._dsn = None
    st._search_path = None
    st._guard_conn = None
    st._conn = conn
    if reconnects is not None:
        def _connect():
            reconnects.append(1)
            return FakePgConn()
        st._connect = _connect
    return st


ACTOR = {"user_id": "u_admin", "email": "admin@example.org", "is_admin": True}


class PostgresAuditAtomicity(unittest.TestCase):

    def _batch_with(self, conn, *needles):
        return [b for b in conn.batches
                if all(any(n in sql for sql, _ in b) for n in needles)]

    def test_delete_and_audit_commit_in_one_batch(self):
        conn = FakePgConn()
        st = _pg_store(conn)
        admin_ops.delete_record(st, ACTOR, "djs", "dj_1", {"dj_id": "dj_1"})
        self.assertEqual(len(self._batch_with(
            conn, "DELETE FROM djs", "INSERT INTO admin_audit_log")), 1)
        self.assertEqual(conn.context_entries, 0, "never `with conn:` in a tx")
        self.assertFalse(conn.closed)

    def test_failed_audit_insert_discards_the_delete(self):
        conn = FakePgConn(fail_on="INSERT INTO admin_audit_log")
        st = _pg_store(conn)
        with self.assertRaises(RuntimeError):
            admin_ops.delete_record(st, ACTOR, "industry_targets", "tgt_1", {})
        self.assertNotIn(True, ["DELETE FROM industry_targets" in s
                                for s in conn.committed_sql()])
        self.assertGreaterEqual(conn.rollbacks, 1)
        self.assertEqual(conn.pending, [])
        self.assertFalse(conn.closed)

    def test_failed_audit_discards_request_update(self):
        request = {"request_id": "req_1", "user_id": "u_pro", "status": "pending",
                   "admin_notes": None}
        conn = FakePgConn(rows={"FROM discovery_requests WHERE request_id": request},
                          fail_on="INSERT INTO admin_audit_log")
        st = _pg_store(conn)
        with self.assertRaises(RuntimeError):
            admin_ops.update_request(st, ACTOR, "req_1", {"status": "declined"})
        self.assertFalse(any("UPDATE discovery_requests" in s
                             for s in conn.committed_sql()))

    def test_failed_audit_discards_user_update(self):
        user = {"user_id": "u_pro", "email": "pro@example.org", "plan": "pro",
                "is_admin": False}
        conn = FakePgConn(rows={"FROM users WHERE user_id": user},
                          fail_on="INSERT INTO admin_audit_log")
        st = _pg_store(conn)
        with self.assertRaises(RuntimeError):
            admin_ops.update_user(st, ACTOR, "u_pro", {"plan": "label"})
        self.assertFalse(any("UPDATE users" in s for s in conn.committed_sql()))

    def _vault_rows(self):
        return {"GROUP BY": {"tier": "vault_only", "assigned": 0, "n": 1},
                "AS record_id": {"record_id": "dj_1",
                                 "visibility_tier": "vault_only",
                                 "assigned_user_id": None},
                "COUNT(*) AS n": {"n": 0}}

    def test_vault_release_and_audit_commit_together_or_not_at_all(self):
        ok = FakePgConn(rows=self._vault_rows())
        admin_ops.vault_release(_pg_store(ok), ACTOR,
                                {"category": "djs", "target_ids": ["dj_1"],
                                 "visibility_tier": "pro_pool"})
        self.assertEqual(len(self._batch_with(
            ok, "UPDATE djs SET", "INSERT INTO admin_audit_log")), 1)

        bad = FakePgConn(rows=self._vault_rows(),
                         fail_on="INSERT INTO admin_audit_log")
        with self.assertRaises(RuntimeError):
            admin_ops.vault_release(_pg_store(bad), ACTOR,
                                    {"category": "djs", "target_ids": ["dj_1"],
                                     "visibility_tier": "pro_pool"})
        self.assertFalse(any("UPDATE djs" in s for s in bad.committed_sql()))

    def test_no_health_check_or_reconnect_mid_transaction(self):
        reconnects = []
        conn = FakePgConn(fail_on="INSERT INTO admin_audit_log")
        st = _pg_store(conn, owns=True, reconnects=reconnects)
        with self.assertRaises(RuntimeError):
            admin_ops.delete_record(st, ACTOR, "djs", "dj_1", {})
        # One health check when the transaction begins, none inside it, and
        # no silent reconnect that could commit half of the operation.
        self.assertEqual(conn.health_checks, 1)
        self.assertEqual(reconnects, [])
        self.assertIs(st._conn, conn)
        self.assertFalse(any("DELETE" in s for s in conn.committed_sql()))

    def test_failed_rollback_replaces_the_connection(self):
        reconnects = []
        conn = FakePgConn(fail_on="INSERT INTO admin_audit_log")

        def broken_rollback():
            raise RuntimeError("server went away")
        conn.rollback = broken_rollback
        st = _pg_store(conn, owns=True, reconnects=reconnects)
        with self.assertRaises(RuntimeError):
            admin_ops.delete_record(st, ACTOR, "djs", "dj_1", {})
        self.assertTrue(conn.closed)           # discarded, uncommitted
        self.assertEqual(reconnects, [1])
        self.assertFalse(any("DELETE" in s for s in conn.committed_sql()))

    def test_begin_settles_earlier_uncommitted_work_separately(self):
        conn = FakePgConn()
        conn.pending.append(("UPDATE djs SET verification=x", []))
        st = _pg_store(conn)
        admin_ops.delete_record(st, ACTOR, "djs", "dj_1", {})
        self.assertEqual(conn.batches[0], [("UPDATE djs SET verification=x", [])])
        self.assertEqual(len(self._batch_with(
            conn, "DELETE FROM djs", "INSERT INTO admin_audit_log")), 1)

    def test_writes_outside_a_transaction_commit_on_their_own(self):
        conn = FakePgConn()
        st = _pg_store(conn)
        st._auth_write("UPDATE users SET name=%s WHERE user_id=%s", ("n", "u"))
        self.assertEqual(conn.committed_sql(), ["UPDATE users SET name=%s WHERE user_id=%s"])
        self.assertFalse(conn.closed)


class PostgresConnectionLifecycle(unittest.TestCase):
    """Writes commit (or roll back) WITHOUT closing the shared connection.

    psycopg's ``with conn:`` closes the connection on exit, which used to
    force a full reconnect after every write. ``FakePgConn.__exit__`` copies
    psycopg 3.3.4 exactly, so any ``with conn:`` left in a write path shows
    up here as a closed connection or a reconnect.
    """

    WRITES = (
        ("_auth_write", lambda st: st._auth_write("UPDATE users SET name=%s", ("n",)),
         "UPDATE users"),
        ("_auth_write_returning", lambda st: st._auth_write_returning(
            "INSERT INTO sessions(x) VALUES (%s) RETURNING x", ("x",)), "INSERT INTO sessions"),
        ("save_dj", lambda st: st.save_dj(
            {"dj_id": "dj_1", "name": "N", "source_urls": [], "verification": {}},
            [{"channel": "email", "value": "a@b.org", "source_url": "https://b.org"}]),
         "INSERT INTO djs"),
        ("delete_dj", lambda st: st.delete_dj("dj_1"), "DELETE FROM djs"),
        ("save_industry_target", lambda st: st.save_industry_target(
            {"target_id": "t1", "category": "music_blog", "name": "N"}, []),
         "INSERT INTO industry_targets"),
        ("delete_industry_target", lambda st: st.delete_industry_target("t1"),
         "DELETE FROM industry_targets"),
        ("delete_track", lambda st: st.delete_track("tr_1"), "DELETE FROM tracks"),
        ("delete_outreach", lambda st: st.delete_outreach("om_1"),
         "DELETE FROM outreach_messages"),
        ("set_outreach_status", lambda st: st.set_outreach_status("om_1", "sent"),
         "UPDATE outreach_messages SET status"),
        ("append_outreach_attempt", lambda st: st.append_outreach_attempt(
            "om_1", {"event": "sent"}), "INSERT INTO outreach_attempts"),
        ("record_link_check", lambda st: st.record_link_check(
            "k", {"url": "https://x.org", "target_kind": "page"}),
         "INSERT INTO submission_link_checks"),
    )

    def test_every_write_commits_and_keeps_the_connection(self):
        for name, write, needle in self.WRITES:
            with self.subTest(write=name):
                reconnects = []
                conn = FakePgConn()
                st = _pg_store(conn, owns=True, reconnects=reconnects)
                write(st)
                write(st)
                self.assertIs(st._conn, conn)
                self.assertFalse(conn.closed)
                self.assertEqual(reconnects, [])
                self.assertEqual(conn.context_entries, 0)
                self.assertEqual(conn.pending, [], "left uncommitted")
                self.assertEqual(sum(needle in s for s in conn.committed_sql()), 2)

    def test_previously_uncommitted_writes_now_commit(self):
        # save_dj, delete_dj, save_industry_target, delete_industry_target,
        # delete_track and delete_outreach never committed before this fix:
        # their rows waited for some later write to commit them, and were
        # lost if the connection was replaced first.
        for name, write, needle in self.WRITES[2:8]:
            with self.subTest(write=name):
                conn = FakePgConn()
                write(_pg_store(conn))
                conn.close()                 # e.g. a reconnect right after
                self.assertTrue(any(needle in s for s in conn.committed_sql()))

    def test_a_failed_write_rolls_back_and_raises(self):
        conn = FakePgConn(fail_on="INSERT INTO dj_channels")
        st = _pg_store(conn)          # injected: never auto-replaced
        with self.assertRaises(RuntimeError):
            st.save_dj({"dj_id": "dj_1", "name": "N"},
                       [{"channel": "email", "value": "a@b.org",
                         "source_url": "https://b.org"}])
        self.assertEqual(conn.committed_sql(), [])
        self.assertEqual(conn.pending, [])
        self.assertGreaterEqual(conn.rollbacks, 1)
        self.assertFalse(conn.closed)
        st.delete_dj("dj_1")          # and the connection is still usable
        self.assertEqual(conn.committed_sql(), ["DELETE FROM djs WHERE dj_id=%s"])

    def test_failed_rollback_on_an_owned_connection_replaces_it(self):
        reconnects = []
        conn = FakePgConn(fail_on="DELETE FROM djs")

        def broken():
            raise RuntimeError("server went away")
        conn.rollback = broken
        st = _pg_store(conn, owns=True, reconnects=reconnects)
        with self.assertRaises(RuntimeError):
            st.delete_dj("dj_1")
        self.assertTrue(conn.closed)
        self.assertEqual(reconnects, [1])
        self.assertIsNot(st._conn, conn)

    def test_a_failed_commit_is_raised_not_swallowed(self):
        conn = FakePgConn()

        def broken():
            raise RuntimeError("commit failed")
        conn.commit = broken
        with self.assertRaises(RuntimeError):
            _pg_store(conn).delete_dj("dj_1")
        self.assertEqual(conn.pending, [], "rolled back after the failed commit")

    def test_writes_inside_a_privileged_transaction_do_not_commit_early(self):
        for name, write, needle in self.WRITES:
            with self.subTest(write=name):
                conn = FakePgConn()
                st = _pg_store(conn)
                with self.assertRaises(KeyError):
                    with st.privileged_transaction():
                        write(st)
                        self.assertEqual(conn.committed_sql(), [])
                        raise KeyError("abort")
                self.assertFalse(any(needle in s for s in conn.committed_sql()))
                self.assertFalse(conn.closed)

    def test_no_psycopg_with_conn_blocks_remain(self):
        import inspect
        from database import pg_store
        src = inspect.getsource(pg_store.PostgresStorage)
        self.assertEqual(re.findall(r"^\s+with (?:self\._conn|conn)\s*:", src, re.M), [])


# ---------------------------------------------------------------------------
# 2. Plan caps cannot be bypassed
# ---------------------------------------------------------------------------

STATION_SUFFIXES = ("", "/intelligence", "/contacts", "/verification",
                    "/submission")


class PlanCapWindow(_Fixture):

    def _limit(self, role, field, value):
        uid = self.users[role]["user_id"]
        self.storage.vault_update_user(uid, {field: value})
        self.users[role] = self.storage.auth_get_user_by_id(uid)

    def _ids(self, body, key, id_field):
        return [row[id_field] for row in body["data"][key]]

    def test_starter_window_prefers_assigned_records(self):
        self._limit("starter", "station_limit", 1)
        for server in SERVERS:
            with self.subTest(server=server):
                status, body = self.call(server, "starter", "GET", "/api/v1/stations")
                self.assertEqual(status, 200)
                self.assertEqual(self._ids(body, "stations", "identity_key"),
                                 [self.station["mine"]])
                self.assertEqual(body["data"]["total"], 1)
                self.assertTrue(body["data"]["plan_cap_reached"])

    def test_search_filters_sort_and_paging_never_leave_the_window(self):
        self._limit("pro", "dj_limit", 2)
        pool_unassigned = sorted([self.dj["free"], self.dj["pro"]])
        window = {self.dj["pro_assigned"], pool_unassigned[0]}
        outside = pool_unassigned[1]
        queries = [
            {}, {"q": "DJ"}, {"q": outside.split("_")[-1]},
            {"q": "free"}, {"q": "pro"}, {"genre": "rock"},
            {"country": "US"}, {"location": "Portland"},
            {"sort": "name", "order": "desc"}, {"sort": "name", "order": "asc"},
            {"sort": "station", "order": "desc"}, {"sort": "discovered", "order": "asc"},
            {"limit": "1", "offset": "0"}, {"limit": "1", "offset": "1"},
            {"limit": "1", "offset": "2"}, {"limit": "1", "offset": "5"},
        ]
        for server in SERVERS:
            seen = set()
            for params in queries:
                with self.subTest(server=server, params=params):
                    status, body = self.call(server, "pro", "GET", "/api/v1/djs",
                                             params=params)
                    self.assertEqual(status, 200, body)
                    ids = set(self._ids(body, "djs", "dj_id"))
                    self.assertTrue(ids <= window, (ids, window))
                    self.assertLessEqual(body["data"]["total"], 2)
                    seen |= ids
            self.assertNotIn(outside, seen)
            self.assertEqual(seen, window)

    def test_targeted_search_for_an_outside_record_finds_nothing(self):
        self._limit("starter", "station_limit", 1)
        self._limit("starter", "industry_target_limit", 1)
        for server in SERVERS:
            with self.subTest(server=server):
                _s, body = self.call(server, "starter", "GET", "/api/v1/stations",
                                     params={"q": "Station free"})
                self.assertEqual(body["data"]["stations"], [])
                self.assertEqual(body["data"]["total"], 0)
                _s, body = self.call(server, "starter", "GET",
                                     "/api/v1/industry-targets",
                                     params={"q": "Blog free", "has_contact": "true"})
                self.assertEqual(body["data"]["industry_targets"], [])

    def test_direct_record_urls_outside_the_window_are_404(self):
        self._limit("starter", "station_limit", 1)
        self._limit("starter", "dj_limit", 1)
        self._limit("starter", "industry_target_limit", 1)
        for server in SERVERS:
            for suffix in STATION_SUFFIXES:
                with self.subTest(server=server, station=suffix):
                    out, _ = self.call(server, "starter", "GET",
                                       f"/api/v1/stations/{self.station['free']}{suffix}")
                    self.assertEqual(out, 404)
                    inside, _ = self.call(server, "starter", "GET",
                                          f"/api/v1/stations/{self.station['mine']}{suffix}")
                    self.assertNotEqual(inside, 404)
            with self.subTest(server=server, record="dj"):
                self.assertEqual(self.call(server, "starter", "GET",
                                           f"/api/v1/djs/{self.dj['free']}")[0], 404)
                self.assertEqual(self.call(server, "starter", "GET",
                                           f"/api/v1/djs/{self.dj['mine']}")[0], 200)
            for suffix in ("", "/channels"):
                with self.subTest(server=server, target=suffix):
                    self.assertEqual(self.call(
                        server, "starter", "GET",
                        f"/api/v1/industry-targets/{self.target['free']}{suffix}")[0], 404)
                    self.assertEqual(self.call(
                        server, "starter", "GET",
                        f"/api/v1/industry-targets/{self.target['mine']}{suffix}")[0], 200)

    def test_outreach_to_a_target_outside_the_window_is_refused(self):
        self._limit("starter", "industry_target_limit", 1)
        with self.assertRaises(ValueError):
            entitled_reads.guard_outreach_recipient(
                self.storage, self.users["starter"],
                {"recipient": {"target_type": "industry_target",
                               "target_id": self.target["free"]}})
        entitled_reads.guard_outreach_recipient(
            self.storage, self.users["starter"],
            {"recipient": {"target_type": "industry_target",
                           "target_id": self.target["mine"]}})

    def test_window_is_identical_for_every_entry_point(self):
        self._limit("pro", "station_limit", 2)
        user = self.users["pro"]
        listed = {s["identity_key"] for s in entitled_reads.stations_page(
            self.storage, user, limit=200, offset=0)["stations"]}
        viewable = {key for key in self.station.values()
                    if ent.can_view(self.storage, user, "stations", key)}
        self.assertEqual(listed, viewable)
        self.assertEqual(len(listed), 2)

    def test_opportunities_use_the_capped_station_scope(self):
        captured = []

        def fake_compute(_repo, _track, **kwargs):
            captured.append(kwargs["visibility"])
            return {"opportunities": [], "total": 0}
        self._limit("pro", "station_limit", 3)
        with mock.patch("submissions.service.get_track", return_value={"track_id": "t"}), \
                mock.patch("opportunity.service.compute_opportunities", fake_compute):
            for server in SERVERS:
                with self.subTest(server=server):
                    status, _ = self.call(server, "pro", "GET", "/api/v1/opportunities",
                                          params={"track_id": "sha256:" + "0" * 64})
                    self.assertEqual(status, 200)
        self.assertEqual([(s.category, s.cap) for s in captured],
                         [("stations", 3), ("stations", 3)])

    def test_admin_and_signed_out_are_not_windowed(self):
        self.assertIsNone(ent.scope_for(self.users["admin"], "djs").cap)
        self.assertIsNone(ent.scope_for(None, "djs").cap)
        status, body = self.call("fastapi", "admin", "GET", "/api/v1/djs")
        self.assertEqual(body["data"]["total"], len(self.dj))

    def test_zero_limit_shows_nothing(self):
        self._limit("pro", "dj_limit", 0)
        _s, body = self.call("stdlib", "pro", "GET", "/api/v1/djs")
        self.assertEqual(body["data"]["djs"], [])
        self.assertEqual(self.call("stdlib", "pro", "GET",
                                   f"/api/v1/djs/{self.dj['pro_assigned']}")[0], 404)


class OutreachRecipientEntitlement(_Fixture):
    """Station / DJ outreach may only name a record the caller can view.

    POST /api/v1/outreach on both servers. Slots (see the matrix fixture):
    ``free`` free pool, ``pro`` pro pool, ``mine`` assigned to the starter,
    ``pro_assigned`` assigned to the Pro user, ``vault`` vault-only.
    """

    def _post(self, server, role, identity_key=None, target_type=None, **extra):
        recipient = {"contact_uid": "cu_test", "name": "Someone",
                     "email": "someone@example.org"}
        if identity_key is not None:
            recipient["identity_key"] = identity_key
        if target_type is not None:
            recipient["target_type"] = target_type
        recipient.update(extra)
        return self.call(server, role, "POST", "/api/v1/outreach",
                         body={"recipient": recipient, "subject": "s", "message": "m"})

    def _outreach_total(self, role):
        _s, body = self.call("stdlib", role, "GET", "/api/v1/outreach")
        return body["data"]["total"]

    def _refused(self, server, role, **kwargs):
        status, body = self._post(server, role, **kwargs)
        self.assertEqual(status, 400, body)
        return body["error"]

    def test_starter_may_reach_only_its_own_pool(self):
        for server in SERVERS:
            before = self._outreach_total("starter")
            for slot, allowed in (("free", True), ("mine", True), ("pro", False),
                                  ("pro_assigned", False), ("vault", False)):
                with self.subTest(server=server, station=slot):
                    status, body = self._post(server, "starter", self.station[slot])
                    self.assertEqual(status, 201 if allowed else 400, body)
                with self.subTest(server=server, dj=slot):
                    status, body = self._post(server, "starter",
                                              "dj:" + self.dj[slot], "dj")
                    self.assertEqual(status, 201 if allowed else 400, body)
            # Only the 4 allowed posts were stored; every refusal wrote nothing.
            self.assertEqual(self._outreach_total("starter"), before + 4)

    def test_pro_reaches_pro_pool_but_not_other_users_assignments(self):
        for server in SERVERS:
            with self.subTest(server=server):
                self.assertEqual(self._post(server, "pro", self.station["pro"])[0], 201)
                self.assertEqual(self._post(server, "pro", self.station["pro_assigned"])[0], 201)
                self._refused(server, "pro", identity_key=self.station["mine"])
                self._refused(server, "pro", identity_key="dj:" + self.dj["vault"],
                              target_type="dj")

    def test_plan_window_applies_to_outreach(self):
        self.storage.vault_update_user(self.users["starter"]["user_id"],
                                       {"station_limit": 1, "dj_limit": 1})
        self.users["starter"] = self.storage.auth_get_user_by_id(
            self.users["starter"]["user_id"])
        for server in SERVERS:
            with self.subTest(server=server):
                # In the pool, but outside a one-record window (assigned first).
                self._refused(server, "starter", identity_key=self.station["free"])
                self._refused(server, "starter", identity_key="dj:" + self.dj["free"],
                              target_type="dj")
                self.assertEqual(self._post(server, "starter", self.station["mine"])[0], 201)

    def test_hidden_and_unknown_records_are_indistinguishable(self):
        for server in SERVERS:
            with self.subTest(server=server):
                hidden = self._refused(server, "starter", identity_key=self.station["vault"])
                unknown = self._refused(server, "starter",
                                        identity_key="domain:no-such-station.example")
                self.assertEqual(hidden, unknown)
                hidden_dj = self._refused(server, "starter",
                                          identity_key="dj:" + self.dj["vault"], target_type="dj")
                unknown_dj = self._refused(server, "starter",
                                           identity_key="dj:dj_doesnotexist", target_type="dj")
                self.assertEqual(hidden_dj, unknown_dj)

    def test_target_type_cannot_be_used_to_skip_the_check(self):
        vault_dj = "dj:" + self.dj["vault"]
        for server in SERVERS:
            for target_type in (None, "station", "", "other", "STATION"):
                with self.subTest(server=server, target_type=target_type):
                    # A dj: key is checked as a DJ whatever the type claims.
                    self._refused(server, "starter", identity_key=vault_dj,
                                  target_type=target_type)
            with self.subTest(server=server, bare_dj_id=True):
                self._refused(server, "starter", identity_key=self.dj["vault"],
                              target_type="dj")
            with self.subTest(server=server, padded=True):
                self._refused(server, "starter",
                              identity_key="  " + self.station["vault"] + "  ")

    def test_admin_is_unrestricted_and_free_form_contacts_still_work(self):
        for server in SERVERS:
            with self.subTest(server=server, who="admin"):
                self.assertEqual(self._post(server, "admin", self.station["vault"])[0], 201)
                self.assertEqual(self._post(server, "admin", "dj:" + self.dj["vault"], "dj")[0], 201)
            with self.subTest(server=server, who="free-form"):
                # No identity_key: names no directory record (unchanged behaviour).
                self.assertEqual(self._post(server, "starter")[0], 201)
                self.assertEqual(self._post(server, "starter", "")[0], 201)

    def test_signed_out_callers_still_get_401(self):
        for server in SERVERS:
            with self.subTest(server=server):
                status, _ = self._post(server, "anonymous", self.station["free"])
                self.assertEqual(status, 401)


class ProviderCredentialIsolation(unittest.TestCase):
    """A SerpAPI key in the shell or .env cannot reach the test process."""

    def _run_child(self, code, **env):
        import subprocess
        import sys
        child_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", **env)
        out = subprocess.run([sys.executable, "-c", code], env=child_env,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return out.stdout.strip()

    def test_variables_are_blank_in_this_process(self):
        from tests._db_safety import PROVIDER_CREDENTIAL_VARS
        self.assertIn("SERPAPI_API_KEY", PROVIDER_CREDENTIAL_VARS)
        for var in PROVIDER_CREDENTIAL_VARS:
            self.assertEqual(os.environ.get(var), "", var)

    def test_a_shell_key_is_blanked_before_any_provider_is_selected(self):
        code = ("import tests, os\n"
                "from discovery.djs.selector import select_djs_discovery_provider\n"
                "p = select_djs_discovery_provider()\n"
                "print(repr(os.environ['SERPAPI_API_KEY']), type(p).__name__,"
                " bool(getattr(p, 'configured', False)))")
        self.assertEqual(
            self._run_child(code, SERPAPI_API_KEY="sk-test-not-real",
                            SERPAPI_BASE_URL="https://serp.invalid"),
            "'' HttpSearchDjsProvider False")

    def test_load_dotenv_cannot_refill_a_blanked_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, ".env")
            with open(env_file, "w", encoding="utf-8") as fh:
                fh.write("SERPAPI_API_KEY=sk-from-dotenv\nDJS_SEARCH_API_KEY=x\n")
            code = ("import tests, os, sys\n"
                    "from dotenv import load_dotenv\n"
                    "load_dotenv(sys.argv[1] if len(sys.argv) > 1 else %r, override=False)\n"
                    "print(repr(os.environ['SERPAPI_API_KEY']), repr(os.environ['DJS_SEARCH_API_KEY']))"
                    % env_file)
            self.assertEqual(self._run_child(code), "'' ''")

    def test_tests_that_need_a_key_still_set_it_explicitly(self):
        from discovery.djs.selector import select_djs_discovery_provider
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": "sk-test-not-real"}):
            self.assertEqual(type(select_djs_discovery_provider()).__name__,
                             "SerpApiSearchDjsProvider")


class CapSqlShape(unittest.TestCase):

    def test_capped_scope_without_table_is_refused(self):
        scope = ent.scope_for({"user_id": "u", "plan": "pro"}, "djs")
        with self.assertRaises(ValueError):
            ent.scope_sql(scope, "?")

    def test_window_sql_is_aligned_on_postgres(self):
        from tests.test_entitlements_matrix import _PgRecorder
        user = {"user_id": "u_pg", "plan": "pro", "station_limit": 5,
                "dj_limit": 6, "industry_target_limit": 7}
        cases = (
            ("stations", "organizations", "identity_key", 5,
             lambda st, s: st.list_stations(limit=5, q="x", exclude_dev=True,
                                            exclude_quarantined=True, visibility=s)),
            ("djs", "djs", "dj_id", 6,
             lambda st, s: st.list_djs(limit=5, q="x", exclude_dev=True,
                                       exclude_rejected=True, visibility=s)),
            ("industry_targets", "industry_targets", "target_id", 7,
             lambda st, s: st.list_industry_targets(limit=5, q="x", visibility=s)),
        )
        for category, table, key, cap, call in cases:
            with self.subTest(category=category):
                st = _pg_store(_PgRecorder())
                try:
                    call(st, ent.scope_for(user, category))
                except Exception:      # row shaping on fake rows is moot
                    pass
                window = f"{key} IN (SELECT {key} FROM {table} WHERE"
                hits = [(sql, p) for sql, p in st._conn.calls if window in sql]
                self.assertTrue(hits)
                for sql, params in hits:
                    self.assertIn(f"LIMIT {cap})", sql)
                    self.assertEqual(sql.count("%s"), len(params), sql)
                    self.assertNotIn("?", sql)


# ---------------------------------------------------------------------------
# 3. Migration 0020 (static: nothing is executed)
# ---------------------------------------------------------------------------

class Migration0020(unittest.TestCase):

    def setUp(self):
        from database.schema_migrations import load_pg_migrations
        self.migrations = load_pg_migrations()
        self.sql = dict((v, s) for v, _f, s in self.migrations)[20]
        self.code = "\n".join(l for l in self.sql.splitlines()
                              if not l.strip().startswith("--"))

    def test_loader_picks_it_up_in_order(self):
        versions = [v for v, _f, _s in self.migrations]
        self.assertEqual(versions, list(range(1, len(versions) + 1)))
        self.assertIn((20, "0020_admin_audit_log_rls.sql"),
                      [(v, f) for v, f, _s in self.migrations])

    def test_enables_rls_without_force_or_permissive_policies(self):
        self.assertRegex(self.code, r"ALTER TABLE admin_audit_log ENABLE ROW LEVEL SECURITY;")
        self.assertNotRegex(self.code.upper(), r"FORCE\s+ROW\s+LEVEL")
        self.assertNotIn("CREATE POLICY", self.code.upper())
        self.assertNotRegex(self.code.upper(), r"\bGRANT\b")

    def test_role_revokes_are_guarded_for_plain_postgres(self):
        for role in ("anon", "authenticated"):
            guard = re.search(
                rf"IF EXISTS \(SELECT 1 FROM pg_catalog\.pg_roles WHERE rolname = '{role}'\) THEN\s+"
                rf"REVOKE ALL ON TABLE admin_audit_log FROM {role};\s+END IF;", self.code)
            self.assertIsNotNone(guard, role)

    def test_touches_only_the_audit_table(self):
        for match in re.finditer(r"(?:ALTER TABLE|ON TABLE)\s+(\w+)", self.code):
            self.assertEqual(match.group(1), "admin_audit_log")
        for word in ("DROP", "DELETE", "UPDATE", "TRUNCATE", "INSERT"):
            self.assertNotRegex(self.code.upper(), rf"\b{word}\b")

    def test_runs_as_one_parameterless_script(self):
        # The runner executes the file without parameters (psycopg's simple
        # query protocol: several statements and DO blocks allowed, and '%'
        # is never interpreted). Keep it free of '%' all the same.
        self.assertNotIn("%", self.code)
        self.assertEqual(self.code.count("$$"), 2)


# ---------------------------------------------------------------------------
# 4. Admin bootstrap (fallback retained)
# ---------------------------------------------------------------------------

class AdminBootstrapRules(unittest.TestCase):

    def setUp(self):
        from auth import admins
        self.admins = admins

    def test_fallback_applies_when_unset_and_warns_once(self):
        with mock.patch.dict(os.environ, {"MIE_ADMIN_EMAILS": " , "}), \
                mock.patch.object(self.admins, "_warned_fallback", False):
            with self.assertLogs("mie.auth.admins", "WARNING") as logs:
                first = self.admins.bootstrap_admin_emails()
                self.admins.bootstrap_admin_emails()
            self.assertEqual(len(logs.records), 1)
            self.assertTrue(self.admins.using_default_bootstrap())
        self.assertEqual(first, frozenset(self.admins._DEFAULT_BOOTSTRAP))

    def test_env_replaces_fallback_and_normalises(self):
        with mock.patch.dict(os.environ, {"MIE_ADMIN_EMAILS": " Boss@Example.com,,ops@EXAMPLE.com "}):
            self.assertEqual(self.admins.bootstrap_admin_emails(),
                             frozenset({"boss@example.com", "ops@example.com"}))
            self.assertFalse(self.admins.using_default_bootstrap())
            self.assertTrue(self.admins.is_bootstrap_admin(" BOSS@example.com "))
            self.assertFalse(self.admins.is_bootstrap_admin(self.admins._DEFAULT_BOOTSTRAP[0]))
            self.assertFalse(self.admins.is_bootstrap_admin(None))

    def test_grant_only_and_no_promotion_of_existing_accounts(self):
        from database.schema import apply_migrations
        from database.service import PersistenceService
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MIE_ADMIN_EMAILS": "a@example.com"}):
                storage = PersistenceService(os.path.join(tmp, "boot.sqlite"))
            try:
                now = "2026-12-18T00:00:00+00:00"
                for uid, email in (("u_a", "a@example.com"), ("u_b", "b@example.com")):
                    with mock.patch.dict(os.environ, {"MIE_ADMIN_EMAILS": "a@example.com"}):
                        storage.auth_save_user({"user_id": uid, "email": email,
                                                "created_at": now, "updated_at": now})
                self.assertTrue(storage.auth_get_user_by_id("u_a")["is_admin"])
                self.assertFalse(storage.auth_get_user_by_id("u_b")["is_admin"])
                # Sign-up path (shared with PostgreSQL): an existing account is
                # never promoted by a changed list (ON CONFLICT DO NOTHING).
                with mock.patch.dict(os.environ, {"MIE_ADMIN_EMAILS": "b@example.com"}):
                    storage.auth_save_user({"user_id": "u_b2", "email": "b@example.com",
                                            "created_at": now, "updated_at": now})
                self.assertFalse(storage.auth_get_user_by_id("u_b")["is_admin"])
                # SQLite startup grant: grants the new list, never revokes.
                with mock.patch.dict(os.environ, {"MIE_ADMIN_EMAILS": "b@example.com"}):
                    apply_migrations(storage._conn)
                self.assertTrue(storage.auth_get_user_by_id("u_b")["is_admin"])
                self.assertTrue(storage.auth_get_user_by_id("u_a")["is_admin"])
            finally:
                storage.close()


# ---------------------------------------------------------------------------
# 5. Live PostgreSQL (only with MIE_TEST_PG_DSN = a DISPOSABLE database)
# ---------------------------------------------------------------------------
#
# Every test gets its own schema: PostgresStorage applies migrations
# 0001-0020 into it on connect, and the schema is dropped afterwards. The
# Phase 0/1 suites below are the SQLite classes re-run unchanged on a real
# PostgreSQL server; the atomicity tests check committed state through a
# SECOND, independent connection.

from tests import test_entitlements_matrix as _matrix  # noqa: E402
from tests import test_phase1_admin_ops as _phase1  # noqa: E402
from tests._db_safety import SKIP_REASON, pg_test_dsn  # noqa: E402


API_ROLES = ("anon", "authenticated", "service_role")


def supabase_like_schema(admin, schema):
    """Give *schema* Supabase's grants before migrations create anything.

    Supabase grants the API roles USAGE on ``public`` and, through default
    privileges of the table-creating role, ALL on every table, sequence and
    function created there. Reproducing that here means every live test runs
    the backend against a schema that migration 0021 had to lock down.
    Does nothing where the roles do not exist (plain PostgreSQL).
    """
    present = [r for (r,) in admin.execute(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(API_ROLES),)).fetchall()]
    if not present:
        return []
    roles = ", ".join(f'"{r}"' for r in present)
    admin.execute(f'GRANT USAGE ON SCHEMA "{schema}" TO {roles}')
    for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
        admin.execute(f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" '
                      f'GRANT ALL ON {kind} TO {roles}')
    return present


class _LivePg:
    """Mixin: run a ``_Fixture`` subclass on a fresh schema of the test DB."""

    def setUp(self):
        dsn = pg_test_dsn()
        if not dsn:
            self.skipTest(SKIP_REASON)
        import uuid
        import psycopg
        from database.pg_store import PostgresStorage
        self.pg_dsn = dsn
        self.pg_schema = "p1risk_" + uuid.uuid4().hex[:12]
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f'CREATE SCHEMA "{self.pg_schema}"')
            supabase_like_schema(admin, self.pg_schema)
        self.addCleanup(self._drop_schema, self.pg_schema)
        factory = lambda _path: PostgresStorage(dsn=dsn, search_path=self.pg_schema)
        with mock.patch.object(_matrix, "PersistenceService", factory):
            super().setUp()

    def _drop_schema(self, schema):
        import psycopg
        with psycopg.connect(self.pg_dsn, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

    def observer(self):
        """A second connection: sees only what the server has committed."""
        import psycopg
        from psycopg.rows import dict_row
        conn = psycopg.connect(self.pg_dsn, autocommit=True, row_factory=dict_row)
        conn.execute(f'SET search_path TO "{self.pg_schema}"')
        self.addCleanup(conn.close)
        return conn


def _live(cls):
    return unittest.skipUnless(pg_test_dsn(), SKIP_REASON)(cls)


# Phase 0 entitlement matrix and Phase 1 admin operations, on PostgreSQL.
@_live
class LivePgListVisibility(_LivePg, _matrix.ListVisibility): pass
@_live
class LivePgRecordVisibility(_LivePg, _matrix.RecordVisibility): pass
@_live
class LivePgDeleteAndAdminRoutes(_LivePg, _matrix.DeleteAndAdminRoutes): pass
@_live
class LivePgIndirectReads(_LivePg, _matrix.IndirectReads): pass
@_live
class LivePgAuditAndUsers(_LivePg, _phase1.AuditAndUsers): pass
@_live
class LivePgVaultManager(_LivePg, _phase1.VaultManager): pass
@_live
class LivePgDiscoveryRequests(_LivePg, _phase1.DiscoveryRequests): pass
@_live
class LivePgPlanReportAndCaps(_LivePg, _phase1.PlanReportAndCaps): pass
@_live
class LivePgIndustryTargetFilters(_LivePg, _phase1.IndustryTargetFilters): pass
@_live
class LivePgPlanCapWindow(_LivePg, PlanCapWindow): pass
@_live
class LivePgOutreachRecipientEntitlement(_LivePg, OutreachRecipientEntitlement): pass


@_live
class LivePgAuditAtomicity(_LivePg, _Fixture):
    """Change + audit row: both committed, or neither (real server)."""

    def _fail_python(self):
        return mock.patch.object(self.storage, "record_admin_audit",
                                 side_effect=RuntimeError("audit store down"))

    def _fail_database(self):
        # A genuine server-side error at INSERT time: the table is missing.
        self.observer().execute("ALTER TABLE admin_audit_log RENAME TO audit_off")
        return mock.patch.object(self.storage, "_unused", create=True)

    def _modes(self, body, verify):
        """For each failure mode: the operation fails, nothing is committed
        (checked through an independent connection), and the storage
        connection is left open and idle."""
        for name in ("python", "database"):
            with self.subTest(failure=name):
                if name == "database":
                    self.setUp()          # fresh schema for the destructive mode
                failure = self._fail_python() if name == "python" else self._fail_database()
                with failure:
                    with self.assertRaises(Exception):
                        body()
                self._assert_connection_clean()
                verify(self.observer())

    def _assert_connection_clean(self):
        from psycopg.pq import TransactionStatus
        conn = self.storage._conn
        self.assertFalse(conn.closed)
        self.assertEqual(conn.info.transaction_status, TransactionStatus.IDLE)

    def _audit_rows(self, obs, action):
        try:
            return obs.execute("SELECT count(*) AS n FROM admin_audit_log "
                               "WHERE action=%s", (action,)).fetchone()["n"]
        except Exception:
            return 0   # table renamed in the database failure mode

    def test_user_update(self):
        def body():
            admin_ops.update_user(self.storage, self.users["admin"],
                                  self.users["pro"]["user_id"],
                                  {"plan": "label", "dj_limit": 7})

        def verify(obs):
            row = obs.execute("SELECT plan, dj_limit FROM users WHERE user_id=%s",
                              (self.users["pro"]["user_id"],)).fetchone()
            self.assertEqual(row["plan"], "pro")
            self.assertNotEqual(row["dj_limit"], 7)
            self.assertEqual(self._audit_rows(obs, "user.update"), 0)
        self._modes(body, verify)

    def test_vault_release(self):
        def body():
            admin_ops.vault_release(self.storage, self.users["admin"],
                                    {"category": "djs", "target_ids": [self.dj["vault"]],
                                     "visibility_tier": "pro_pool"})

        def verify(obs):
            row = obs.execute("SELECT visibility_tier FROM djs WHERE dj_id=%s",
                              (self.dj["vault"],)).fetchone()
            self.assertEqual(row["visibility_tier"], "vault_only")
        self._modes(body, verify)

    def test_request_update(self):
        def body():
            request = self.storage.create_discovery_request(
                self.users["pro"], {"category": "dj"})
            self._request_id = request["request_id"]
            admin_ops.update_request(self.storage, self.users["admin"],
                                     request["request_id"], {"status": "declined"})

        def verify(obs):
            self.assertEqual(obs.execute(
                "SELECT status FROM discovery_requests WHERE request_id=%s",
                (self._request_id,)).fetchone()["status"], "pending")
        self._modes(body, verify)

    def test_request_fulfil(self):
        def body():
            request = self.storage.create_discovery_request(
                self.users["pro"], {"category": "dj"})
            self._request_id = request["request_id"]
            admin_ops.fulfil_request(self.storage, self.users["admin"],
                                     request["request_id"],
                                     {"target_ids": [self.dj["vault"]]})

        def verify(obs):
            self.assertEqual(obs.execute(
                "SELECT status FROM discovery_requests WHERE request_id=%s",
                (self._request_id,)).fetchone()["status"], "pending")
            self.assertIsNone(obs.execute(
                "SELECT assigned_user_id FROM djs WHERE dj_id=%s",
                (self.dj["vault"],)).fetchone()["assigned_user_id"])
        self._modes(body, verify)

    def test_dj_delete(self):
        def body():
            admin_ops.delete_record(self.storage, self.users["admin"], "djs",
                                    self.dj["vault"], {})

        def verify(obs):
            self.assertEqual(obs.execute("SELECT count(*) AS n FROM djs WHERE dj_id=%s",
                                         (self.dj["vault"],)).fetchone()["n"], 1)
        self._modes(body, verify)

    def test_industry_target_delete_keeps_record_and_channels(self):
        def body():
            admin_ops.delete_record(self.storage, self.users["admin"],
                                    "industry_targets", self.target["vault"], {})

        def verify(obs):
            self.assertEqual(obs.execute(
                "SELECT count(*) AS n FROM industry_targets WHERE target_id=%s",
                (self.target["vault"],)).fetchone()["n"], 1)
            self.assertGreater(obs.execute(
                "SELECT count(*) AS n FROM industry_target_channels WHERE target_id=%s",
                (self.target["vault"],)).fetchone()["n"], 0)
        self._modes(body, verify)

    def test_success_is_committed_and_visible_to_another_connection(self):
        obs = self.observer()
        admin_ops.delete_record(self.storage, self.users["admin"], "djs",
                                self.dj["vault"], {"dj_id": self.dj["vault"]})
        admin_ops.update_user(self.storage, self.users["admin"],
                              self.users["pro"]["user_id"], {"plan": "label"})
        self.assertEqual(obs.execute("SELECT count(*) AS n FROM djs WHERE dj_id=%s",
                                     (self.dj["vault"],)).fetchone()["n"], 0)
        self.assertEqual(self._audit_rows(obs, "record.delete"), 1)
        self.assertEqual(self._audit_rows(obs, "user.update"), 1)
        self._assert_connection_clean()

    def test_uncommitted_change_is_invisible_until_commit(self):
        obs = self.observer()
        uid = self.users["pro"]["user_id"]
        read = lambda: obs.execute("SELECT plan FROM users WHERE user_id=%s",
                                   (uid,)).fetchone()["plan"]
        with self.storage.privileged_transaction():
            self.storage.vault_update_user(uid, {"plan": "label"})
            self.storage.record_admin_audit(self.users["admin"], "user.update",
                                            "user", uid, None, None)
            self.assertEqual(read(), "pro")
            self.assertEqual(self._audit_rows(obs, "user.update"), 0)
        self.assertEqual(read(), "label")
        self.assertEqual(self._audit_rows(obs, "user.update"), 1)

    def test_storage_keeps_working_after_a_rollback(self):
        with self._fail_python():
            with self.assertRaises(RuntimeError):
                admin_ops.update_user(self.storage, self.users["admin"],
                                      self.users["pro"]["user_id"], {"plan": "label"})
        self._assert_connection_clean()
        _s, body = self.call("fastapi", "admin", "GET", "/api/v1/djs")
        self.assertEqual(body["data"]["total"], len(self.dj))
        admin_ops.update_user(self.storage, self.users["admin"],
                              self.users["pro"]["user_id"], {"plan": "label"})
        self.assertEqual(self.observer().execute(
            "SELECT plan FROM users WHERE user_id=%s",
            (self.users["pro"]["user_id"],)).fetchone()["plan"], "label")

    def test_audit_table_has_rls_enabled_not_forced(self):
        row = self.observer().execute(
            "SELECT c.relrowsecurity AS rls, c.relforcerowsecurity AS forced "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname=%s AND c.relname='admin_audit_log'",
            (self.pg_schema,)).fetchone()
        self.assertEqual((row["rls"], row["forced"]), (True, False))
        version = self.observer().execute(
            "SELECT max(version) AS v FROM schema_migrations").fetchone()["v"]
        from database.schema_migrations import load_pg_migrations
        self.assertEqual(version, load_pg_migrations()[-1][0])


@_live
class LivePgConnectionLifecycle(_LivePg, _Fixture):
    """Writes commit without dropping the server session (real server)."""

    def _backend_pid(self):
        with self.storage._lock:
            return self.storage._conn.execute("SELECT pg_backend_pid() AS p").fetchone()["p"]

    def test_writes_reuse_one_server_session(self):
        pid = self._backend_pid()
        uid = self.users["pro"]["user_id"]
        for name in ("a", "b", "c"):
            self.storage.auth_update_user_name(uid, name, "2026-12-18T00:00:00+00:00")
            self.storage.set_outreach_status("om_none", "sent")
            self.storage.delete_dj("dj_doesnotexist")
        self.assertEqual(self._backend_pid(), pid)
        self.assertEqual(self.observer().execute(
            "SELECT name FROM users WHERE user_id=%s", (uid,)).fetchone()["name"], "c")

    def test_save_and_delete_are_committed_immediately(self):
        from djs import service as dj_service
        obs = self.observer()
        dj_id = dj_service.create_dj(self.storage, payload=_matrix._dj_payload("live"))["dj_id"]
        self.assertEqual(obs.execute("SELECT count(*) AS n FROM djs WHERE dj_id=%s",
                                     (dj_id,)).fetchone()["n"], 1)
        self.storage.delete_dj(dj_id)
        self.assertEqual(obs.execute("SELECT count(*) AS n FROM djs WHERE dj_id=%s",
                                     (dj_id,)).fetchone()["n"], 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
