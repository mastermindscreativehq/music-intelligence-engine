"""OAuth sign-in handoff codes are stored in the database and redeemed atomically.

The handoff used to live in process memory, which breaks under multiple workers
or replicas (a code issued by one process cannot be redeemed by another). These
tests pin the database-backed behavior:

- codes are high-entropy and only their SHA-256 hash is stored;
- a stored row never contains the code, a session token, or any credential;
- codes expire and are single-use;
- redemption works across independent connections, across OS processes, and
  across separate application instances that share one database;
- the PostgreSQL backend is exercised when a test DSN is configured.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from auth.service import AuthService
from backend import routes
from database.service import PersistenceService

ROOT = Path(__file__).resolve().parents[1]

# The routes helper stamps with this format; tests pick instants with it too.
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _child_redeem(db_path: str, code: str) -> str:
    """Run a real redemption in a separate OS process; prints token or NONE."""
    script = (
        "import sys\n"
        "from database.service import PersistenceService\n"
        "from backend import routes\n"
        "svc = PersistenceService(sys.argv[1])\n"
        "token = routes.redeem_auth_handoff(svc, sys.argv[2])\n"
        "print(token if token else 'NONE')\n"
        "svc.close()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, db_path, code],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
        stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise AssertionError(f"child failed: {proc.stderr}")
    return proc.stdout.strip().splitlines()[-1]


_RACE_CHILD = (
    "import sys\n"
    "from database.service import PersistenceService\n"
    "from backend import routes\n"
    "svc = PersistenceService(sys.argv[1])\n"
    "print('READY', flush=True)\n"
    "sys.stdin.readline()\n"  # barrier: released only when the parent sends GO
    "token = routes.redeem_auth_handoff(svc, sys.argv[2])\n"
    "print(token if token else 'NONE', flush=True)\n"
    "svc.close()\n"
)


_RACE_WATCHDOG_SECONDS = 90


def _race_redeem(db_path: str, code: str, parties: int = 2) -> list[str]:
    """Start ``parties`` real OS processes, release them together, and return every result.

    Each child imports the application, reports READY, then blocks on stdin.
    The parent waits for every READY before sending GO to all of them, so the
    redemptions are issued concurrently. Each result is the session token or NONE.

    Bounded: stderr goes to temporary files (no pipe that could fill and block a
    child), and a watchdog kills every child if the barrier is not reached in
    time, so a stalled child fails the test instead of hanging the run.
    """
    scratch = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    procs, err_paths = [], []
    try:
        for index in range(parties):
            err_path = os.path.join(scratch.name, f"child{index}.err")
            err_paths.append(err_path)
            err_file = open(err_path, "w", encoding="utf-8")
            try:
                procs.append(subprocess.Popen(
                    [sys.executable, "-c", _RACE_CHILD, db_path, code],
                    cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=err_file, text=True, encoding="utf-8"))
            finally:
                err_file.close()

        def _kill_all():
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()

        watchdog = threading.Timer(_RACE_WATCHDOG_SECONDS, _kill_all)
        watchdog.start()
        try:
            for proc, err_path in zip(procs, err_paths):
                ready = proc.stdout.readline().strip()
                if ready != "READY":
                    raise AssertionError(
                        f"child did not reach the barrier: {ready!r} "
                        f"{open(err_path, encoding='utf-8').read()[-800:]}")
            for proc in procs:
                proc.stdin.write("GO\n")
                proc.stdin.flush()
            results = []
            for proc, err_path in zip(procs, err_paths):
                out, _ = proc.communicate(timeout=_RACE_WATCHDOG_SECONDS)
                if proc.returncode != 0:
                    raise AssertionError(
                        f"child failed: {open(err_path, encoding='utf-8').read()[-800:]}")
                results.append(out.strip().splitlines()[-1])
            return results
        finally:
            watchdog.cancel()
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        scratch.cleanup()


class HandoffStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = os.path.join(self._tmp.name, "handoff.db")
        self.svc = PersistenceService(self.db_path)
        self.auth = AuthService(self.svc)
        self.user = self.auth.create_user("handoff@example.com")

    def tearDown(self):
        self.svc.close()
        self._tmp.cleanup()

    def _row_count(self, table):
        return int(self.svc._conn.execute(
            f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

    # -- secrecy and entropy ------------------------------------------------

    def test_code_is_high_entropy_and_only_its_hash_is_stored(self):
        code = routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
        # token_urlsafe(32) carries 256 bits: 43 URL-safe characters.
        self.assertGreaterEqual(len(code), 43)
        rows = self.svc._conn.execute(
            "SELECT * FROM oauth_handoff").fetchall()
        self.assertEqual(len(rows), 1)
        row = dict(rows[0])
        self.assertEqual(row["code_hash"],
                         hashlib.sha256(code.encode("utf-8")).hexdigest())
        for value in row.values():
            self.assertNotEqual(value, code)
            self.assertNotIn(code, str(value))

    def test_stored_row_holds_no_session_token_and_no_session_is_created_early(self):
        sessions_before = self._row_count("user_sessions")
        routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
        self.assertEqual(self._row_count("user_sessions"), sessions_before)
        columns = {r["name"] for r in self.svc._conn.execute(
            "PRAGMA table_info(oauth_handoff)").fetchall()}
        self.assertEqual(columns,
                         {"code_hash", "user_id", "created_at", "expires_at"})

    def test_codes_are_unique(self):
        codes = {routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
                 for _ in range(50)}
        self.assertEqual(len(codes), 50)

    # -- single use -----------------------------------------------------------

    def test_code_redeems_exactly_once(self):
        code = routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
        token = routes.redeem_auth_handoff(self.svc, code, now=T0 + timedelta(seconds=1))
        self.assertIsNotNone(token)
        session = self.auth.get_session(token)
        self.assertEqual(session["user_id"], self.user["user_id"])
        self.assertIsNone(routes.redeem_auth_handoff(
            self.svc, code, now=T0 + timedelta(seconds=2)))
        self.assertEqual(self._row_count("oauth_handoff"), 0)

    def test_unknown_or_empty_code_is_rejected(self):
        self.assertIsNone(routes.redeem_auth_handoff(self.svc, "not-issued", now=T0))
        self.assertIsNone(routes.redeem_auth_handoff(self.svc, "", now=T0))

    # -- expiration -----------------------------------------------------------

    def test_code_is_valid_just_inside_the_ttl_and_rejected_after_it(self):
        ttl = routes.HANDOFF_TTL_SECONDS
        inside = routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
        self.assertIsNotNone(routes.redeem_auth_handoff(
            self.svc, inside, now=T0 + timedelta(seconds=ttl - 1)))
        expired = routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
        self.assertIsNone(routes.redeem_auth_handoff(
            self.svc, expired, now=T0 + timedelta(seconds=ttl + 1)))

    def test_expired_rows_are_purged_when_new_codes_are_issued(self):
        routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
        self.assertEqual(self._row_count("oauth_handoff"), 1)
        later = T0 + timedelta(seconds=routes.HANDOFF_TTL_SECONDS + 30)
        routes.issue_auth_handoff(self.svc, self.user["user_id"], now=later)
        self.assertEqual(self._row_count("oauth_handoff"), 1)

    def test_ttl_is_short(self):
        self.assertLessEqual(routes.HANDOFF_TTL_SECONDS, 120)

    # -- cross-connection and cross-process ----------------------------------

    def test_code_issued_on_one_connection_redeems_on_another(self):
        other = PersistenceService(self.db_path)
        try:
            code = routes.issue_auth_handoff(self.svc, self.user["user_id"], now=T0)
            token = routes.redeem_auth_handoff(other, code, now=T0)
            self.assertIsNotNone(token)
            self.assertIsNone(routes.redeem_auth_handoff(self.svc, code, now=T0))
        finally:
            other.close()

    def test_cross_process_redemption_is_single_use(self):
        # Two real OS processes redeem the SAME code at the same moment (released
        # together by a barrier). Exactly one may receive a session and the other
        # must be refused. Repeated over several fresh codes to widen coverage.
        for round_number in range(3):
            with self.subTest(round=round_number):
                code = routes.issue_auth_handoff(self.svc, self.user["user_id"])
                results = _race_redeem(self.db_path, code, parties=2)
                self.assertEqual(len(results), 2)
                winners = [r for r in results if r != "NONE"]
                refused = [r for r in results if r == "NONE"]
                self.assertEqual(len(winners), 1,
                                 f"expected exactly one redemption, got {results}")
                self.assertEqual(len(refused), 1,
                                 f"expected exactly one refusal, got {results}")
                self.assertEqual(self.auth.get_session(winners[0])["user_id"],
                                 self.user["user_id"])
        self.assertEqual(self._row_count("oauth_handoff"), 0)

    def test_cross_process_redemption_succeeds_for_a_code_from_another_process(self):
        code = routes.issue_auth_handoff(self.svc, self.user["user_id"])
        token = _child_redeem(self.db_path, code)
        self.assertNotEqual(token, "NONE")
        self.assertIsNotNone(self.auth.get_session(token))
        self.assertEqual(_child_redeem(self.db_path, code), "NONE")


class HandoffEndpointAcrossInstancesTests(unittest.TestCase):
    """Two application instances over one database stand in for two replicas."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = os.path.join(self._tmp.name, "replicas.db")
        seed = PersistenceService(self.db_path)
        self.user = AuthService(seed).create_user("replica@example.com")
        seed.close()
        from fastapi.testclient import TestClient
        from backend.app import create_app
        self.storage_a = PersistenceService(self.db_path)
        self.storage_b = PersistenceService(self.db_path)
        self.app_a = TestClient(create_app(self.storage_a), raise_server_exceptions=False)
        self.app_b = TestClient(create_app(self.storage_b), raise_server_exceptions=False)

    def tearDown(self):
        self.storage_a.close()
        self.storage_b.close()
        self._tmp.cleanup()

    def test_code_minted_by_one_replica_is_redeemed_by_another(self):
        code = routes.issue_auth_handoff(self.storage_a, self.user["user_id"])
        redeemed = self.app_b.post("/api/v1/auth/handoff", json={"code": code})
        self.assertEqual(redeemed.status_code, 200)
        token = redeemed.json()["data"]["session"]["session_token"]
        me = self.app_a.get("/api/v1/auth/me",
                            headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["data"]["user"]["email"], "replica@example.com")

    def test_replayed_code_is_refused_by_every_replica(self):
        code = routes.issue_auth_handoff(self.storage_a, self.user["user_id"])
        self.assertEqual(self.app_a.post("/api/v1/auth/handoff",
                                         json={"code": code}).status_code, 200)
        for client in (self.app_a, self.app_b):
            replay = client.post("/api/v1/auth/handoff", json={"code": code})
            self.assertEqual(replay.status_code, 401)
            self.assertEqual(replay.json()["error"]["code"], "handoff_invalid")


@unittest.skipUnless(os.environ.get("MIE_TEST_PG_DSN"),
                     "set MIE_TEST_PG_DSN to a disposable PostgreSQL database")
class PostgresHandoffStoreTests(unittest.TestCase):
    def test_pg_handoff_is_single_use_across_storage_instances(self):
        from database.pg_store import PostgresStorage
        dsn = os.environ["MIE_TEST_PG_DSN"]
        first = PostgresStorage(dsn=dsn)
        second = PostgresStorage(dsn=dsn)
        try:
            user = AuthService(first).create_user(
                f"pg-handoff-{os.urandom(4).hex()}@example.com")
            code = routes.issue_auth_handoff(first, user["user_id"])
            self.assertIsNotNone(routes.redeem_auth_handoff(second, code))
            self.assertIsNone(routes.redeem_auth_handoff(first, code))
        finally:
            first.close()
            second.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
