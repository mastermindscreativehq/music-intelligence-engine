"""Stale SerpAPI reservations and their manual settlement; n8n rotation errors.

* An unfinished reservation (no ``completed_at``) stays counted in the rolling
  168-hour window at its full reserved count, whatever its age, until an
  administrator settles it with a VERIFIED actual count. Nothing settles or
  releases a reservation automatically.
* Finished rows are read by ``completed_at``: a run of any length is counted.
* SQLite and PostgreSQL run the same budget query and agree exactly (the
  PostgreSQL half needs ``MIE_TEST_PG_DSN`` -> a disposable server).
* The n8n station rotation fails visibly on everything but 202 and 429.

No network: no SerpAPI, no Account API (offline fetcher), no production DSN.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from backend import admin_ops
from backend.app import create_app
from backend.routes import dispatch
from database.service import PersistenceService
from discovery import serpapi_budget as sb
from discovery import spend
from tests._db_safety import SKIP_REASON, OfflineAccountFetcher, pg_test_dsn
from tests.entitlement_helpers import make_user

ROOT = Path(__file__).resolve().parents[1]
H168 = timedelta(hours=168)
ENV = {
    "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
    "MIE_SERPAPI_BILLING_CYCLE_DAY": "16",
    "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "",      # default 8
    "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "",     # default 56
    "MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
    "MIE_SERPAPI_RESERVE": "0",
    "MIE_SPEND_LOCK_TIMEOUT_SECONDS": "",
    "SERPAPI_API_KEY": "",
}
ADMIN = {"user_id": "usr_admin_1", "email": "ops@example.org"}
REASON = "Verified against the SerpAPI dashboard search history"


def _row(run_id, started, n, *, completed=None, status=None,
         provider=spend.SPEND_PROVIDER, org="radio"):
    return {"run_id": run_id, "organization_type": org, "config": {},
            "provider": provider,
            "status": status or ("completed" if completed else "running"),
            "queries_run": n, "candidates_found": 0, "records_ingested": 0,
            "duplicates": 0, "failures": 0, "error": None,
            "started_at": started.isoformat(),
            "completed_at": completed.isoformat() if completed else None}


def _rid(i: int) -> str:
    return f"job_{i:024x}"


class _Store(unittest.TestCase):
    """One SQLite store, real limits (8 / 56 / 250), offline Account API."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "r.db"))
        self.addCleanup(self.repo.close)
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        sb.set_account_fetcher(OfflineAccountFetcher())
        self.addCleanup(sb.set_account_fetcher, OfflineAccountFetcher())

    def row(self, run_id):
        return self.repo.get_discovery_job(run_id)

    def settlements(self):
        return self.repo.list_reservation_settlements(limit=100)

    def audit(self):
        rows, _ = self.repo.list_admin_audit(
            action="discovery.reservation.settle", limit=100)
        return rows


# ---------------------------------------------------------------------------
# 1. Unfinished reservations stay counted; long runs are found
# ---------------------------------------------------------------------------

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


class UnfinishedReservationsStayCounted(_Store):

    def test_unfinished_reservation_older_than_168_hours_stays_counted(self):
        self.repo.record_discovery_job(_row(_rid(1), NOW - timedelta(days=10), 8))
        state = sb.compute_state(self.repo, now=NOW)
        self.assertEqual(state.used_rolling_168h, 8)
        self.assertEqual(state.weekly_room_now, 48)
        self.assertEqual(state.unsettled_reservations, 1)
        self.assertEqual(state.unsettled_requests, 8)
        self.assertEqual(state.oldest_unsettled_started_at,
                         (NOW - timedelta(days=10)).isoformat())

    def test_unfinished_reservation_before_the_scan_and_cycle_stays_counted(self):
        # 90 days old: before the billing cycle and the scan date.
        self.repo.record_discovery_job(_row(_rid(1), NOW - timedelta(days=90), 6,
                                            status="queued"))
        for later in (NOW, NOW + timedelta(days=30), NOW + timedelta(days=400)):
            with self.subTest(at=later):
                self.assertEqual(
                    sb.compute_state(self.repo, now=later).used_rolling_168h, 6)

    def test_unfinished_reservations_alone_can_block_until_settled(self):
        for i in range(7):
            self.repo.record_discovery_job(
                _row(_rid(i + 1), NOW - timedelta(days=20 + i), 8))
        state = sb.compute_state(self.repo, now=NOW)
        self.assertEqual(state.used_rolling_168h, 56)
        self.assertTrue(state.blocked_until_settled)
        self.assertIsNone(state.weekly_frees_at)
        self.assertEqual(state.available, {"dj": 0, "industry": 0, "radio": 0})
        with self.assertRaises(spend.SpendCapExceeded):
            with spend.ledger_guard(self.repo):
                spend.reserve_budget(self.repo, now=NOW, category="radio")
        summary = sb.display_summary(self.repo, now=NOW)
        self.assertIn("until an administrator settles them",
                      summary["blocked_message"])
        self.assertEqual(summary["weekly"]["unsettled_reservations"], 7)
        self.assertEqual(summary["weekly"]["unsettled_requests"], 56)

    def test_budget_reads_never_release_anything(self):
        self.repo.record_discovery_job(_row(_rid(1), NOW - timedelta(days=30), 8))
        for _ in range(3):
            sb.compute_state(self.repo, now=NOW)
            sb.display_summary(self.repo, now=NOW)
            admin_ops.reservations(self.repo, {})
        row = self.row(_rid(1))
        self.assertIsNone(row["completed_at"])
        self.assertEqual(row["queries_run"], 8)
        self.assertEqual(self.settlements(), [])

    def test_other_providers_still_do_not_count(self):
        self.repo.record_discovery_job(_row(
            _rid(1), NOW - timedelta(days=30), 8,
            provider="djs_http_search:example"))
        self.assertEqual(sb.compute_state(self.repo, now=NOW).used_rolling_168h, 0)


class LongRunsAreCounted(_Store):
    """No run-length assumption: finished rows are read by completed_at."""

    def test_run_longer_than_24_hours_finishing_inside_the_window(self):
        start = NOW - H168 - timedelta(days=3)          # 3 days before window
        done = NOW - H168 + timedelta(hours=1)          # finished inside
        self.repo.record_discovery_job(_row(_rid(1), start, 5, completed=done))
        self.assertEqual(sb.compute_state(self.repo, now=NOW).used_rolling_168h, 5)
        just_inside = done + H168 - timedelta(microseconds=1)
        self.assertEqual(
            sb.compute_state(self.repo, now=just_inside).used_rolling_168h, 5)
        self.assertEqual(
            sb.compute_state(self.repo, now=done + H168).used_rolling_168h, 0)

    def test_run_of_twenty_days(self):
        start = NOW - timedelta(days=20)
        done = NOW - timedelta(hours=2)
        self.repo.record_discovery_job(_row(_rid(1), start, 7, completed=done))
        state = sb.compute_state(self.repo, now=NOW)
        self.assertEqual(state.used_rolling_168h, 7)
        self.assertEqual(state.window_next_release_at, (done + H168).isoformat())

    def test_finished_before_the_window_is_not_counted(self):
        start = NOW - timedelta(days=12)
        done = NOW - H168 - timedelta(seconds=1)
        self.repo.record_discovery_job(_row(_rid(1), start, 7, completed=done))
        self.assertEqual(sb.compute_state(self.repo, now=NOW).used_rolling_168h, 0)

    def test_budget_query_returns_exactly_the_needed_rows(self):
        rows = {
            _rid(1): _row(_rid(1), NOW - timedelta(days=40), 1),          # unfinished
            _rid(2): _row(_rid(2), NOW - timedelta(days=40), 1,
                          completed=NOW - timedelta(days=39)),            # old, done
            _rid(3): _row(_rid(3), NOW - timedelta(days=12), 1,
                          completed=NOW - timedelta(days=2)),             # long run
            _rid(4): _row(_rid(4), NOW - timedelta(days=1), 1,
                          completed=NOW - timedelta(hours=20)),           # recent
        }
        for r in rows.values():
            self.repo.record_discovery_job(r)
        got = self.repo.list_discovery_jobs_for_budget(
            started_since=(NOW - timedelta(days=5)).date().isoformat(),
            completed_since=(NOW - H168).date().isoformat(), limit=100)
        self.assertEqual({r["run_id"] for r in got}, {_rid(1), _rid(3), _rid(4)})


# ---------------------------------------------------------------------------
# 2. Settlement (admin only, verified count, immutable trail)
# ---------------------------------------------------------------------------

class Settlement(_Store):

    def stale(self, i=1, n=8, age=timedelta(days=9), status="running"):
        started = datetime.now(timezone.utc) - age
        self.repo.record_discovery_job(_row(_rid(i), started, n, status=status))
        return _rid(i), started

    def settle(self, run_id, actual, reason=REASON, actor=ADMIN):
        return admin_ops.settle_reservation(
            self.repo, actor, run_id,
            {"actual_requests": actual, "reason": reason})

    def assert_untouched(self, run_id, n=8):
        row = self.row(run_id)
        self.assertIsNone(row["completed_at"])
        self.assertEqual(row["queries_run"], n)
        self.assertNotEqual(row["status"], "settled")
        self.assertEqual(self.settlements(), [])
        self.assertEqual(self.audit(), [])

    def test_valid_settlement_records_everything(self):
        run_id, started = self.stale(n=8)
        before = datetime.now(timezone.utc)
        out = self.settle(run_id, 3)["settlement"]
        after = datetime.now(timezone.utc)
        row = self.row(run_id)
        self.assertEqual(row["status"], "settled")
        self.assertEqual(row["queries_run"], 3)
        self.assertEqual(row["completed_at"], out["settled_at"])
        settled_at = datetime.fromisoformat(out["settled_at"])
        self.assertTrue(before <= settled_at <= after)
        [record] = self.settlements()
        for key, value in {"run_id": run_id, "organization_type": "radio",
                           "prior_status": "running",
                           "started_at": started.isoformat(),
                           "reserved_requests": 8, "actual_requests": 3,
                           "actor_id": ADMIN["user_id"],
                           "actor_email": ADMIN["email"],
                           "reason": REASON}.items():
            self.assertEqual(record[key], value, key)
        [audit] = self.audit()
        self.assertEqual(audit["actor_email"], ADMIN["email"])
        self.assertEqual(audit["target_id"], run_id)
        self.assertEqual(audit["before_state"]["reserved_requests"], 8)
        self.assertIsNone(audit["before_state"]["completed_at"])
        self.assertEqual(audit["after_state"]["actual_requests"], 3)
        self.assertEqual(audit["after_state"]["reason"], REASON)
        self.assertEqual(audit["after_state"]["settlement_id"],
                         record["settlement_id"])

    def test_zero_and_full_counts_are_valid(self):
        for i, actual in ((1, 0), (2, 8)):
            with self.subTest(actual=actual):
                run_id, _ = self.stale(i=i, n=8)
                self.assertEqual(
                    self.settle(run_id, actual)["settlement"]["actual_requests"],
                    actual)

    def test_invalid_counts_are_refused_and_change_nothing(self):
        run_id, _ = self.stale(n=8)
        for bad in (-1, 9, 100, True, False, 2.5, "3", None, [3], {"n": 3}):
            with self.subTest(actual=bad):
                with self.assertRaises(admin_ops.OpError) as ctx:
                    self.settle(run_id, bad)
                self.assertEqual(ctx.exception.status, 400)
                self.assert_untouched(run_id)

    def test_missing_count_is_refused_never_defaulted(self):
        run_id, _ = self.stale(n=8)
        with self.assertRaises(admin_ops.OpError) as ctx:
            admin_ops.settle_reservation(self.repo, ADMIN, run_id,
                                         {"reason": REASON})
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("actual_requests is required", str(ctx.exception))
        self.assert_untouched(run_id)

    def test_reason_is_mandatory(self):
        run_id, _ = self.stale(n=8)
        for reason in (None, "", "   ", "too short"):
            with self.subTest(reason=reason):
                with self.assertRaises(admin_ops.OpError) as ctx:
                    self.settle(run_id, 3, reason=reason)
                self.assertEqual(ctx.exception.status, 400)
                self.assert_untouched(run_id)

    def test_actor_must_be_identified(self):
        run_id, _ = self.stale(n=8)
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.settle(run_id, 3, actor={"user_id": "x"})
        self.assertEqual(ctx.exception.status, 403)
        self.assert_untouched(run_id)

    def test_recent_reservation_cannot_be_settled_yet(self):
        run_id, _ = self.stale(n=8, age=timedelta(hours=5, minutes=59))
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.settle(run_id, 3)
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (409, "reservation_too_recent"))
        self.assert_untouched(run_id)

    def test_finished_unknown_and_double_settlement(self):
        done = datetime.now(timezone.utc) - timedelta(days=3)
        self.repo.record_discovery_job(_row(_rid(5), done - timedelta(hours=1),
                                            4, completed=done))
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.settle(_rid(5), 2)
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.settle(_rid(99), 2)
        self.assertEqual(ctx.exception.status, 404)
        run_id, _ = self.stale(n=8)
        self.settle(run_id, 2)
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.settle(run_id, 1)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(len(self.settlements()), 1)
        self.assertEqual(self.row(run_id)["queries_run"], 2)

    def test_settlement_trail_is_append_only(self):
        run_id, _ = self.stale(n=8)
        self.settle(run_id, 3)
        for sql in ("UPDATE discovery_reservation_settlements "
                    "SET actual_requests = 0",
                    "DELETE FROM discovery_reservation_settlements"):
            with self.subTest(sql=sql):
                with self.assertRaises(sqlite3.DatabaseError) as ctx:
                    with self.repo._lock, self.repo._conn:
                        self.repo._conn.execute(sql)
                self.assertIn("append-only", str(ctx.exception))
        [record] = self.settlements()
        self.assertEqual(record["actual_requests"], 3)

    def test_a_late_worker_write_never_overwrites_a_settlement(self):
        run_id, started = self.stale(n=8)
        self.settle(run_id, 3)
        late = _row(run_id, started, 8, completed=datetime.now(timezone.utc))
        self.repo.record_discovery_job(late)
        row = self.row(run_id)
        self.assertEqual((row["status"], row["queries_run"]), ("settled", 3))

    def test_budget_after_settlement(self):
        run_id, started = self.stale(n=8, age=timedelta(days=9))
        now = datetime.now(timezone.utc)
        self.assertEqual(sb.compute_state(self.repo, now=now).used_rolling_168h, 8)
        settled_at = datetime.fromisoformat(
            self.settle(run_id, 3)["settlement"]["settled_at"])
        # Counted at its verified 3 from the settlement instant for 168 hours
        # (conservative: never less than it really was) ...
        state = sb.compute_state(self.repo, now=settled_at)
        self.assertEqual((state.used_rolling_168h, state.unsettled_reservations),
                         (3, 0))
        self.assertEqual(sb.compute_state(
            self.repo, now=settled_at + H168 - timedelta(microseconds=1)
        ).used_rolling_168h, 3)
        # ... then it leaves the window like any finished row.
        self.assertEqual(sb.compute_state(
            self.repo, now=settled_at + H168).used_rolling_168h, 0)
        # Daily/cycle usage stays on its start day, at the verified count.
        day = sb._by_day(sb.ledger_entries(self.repo, started.date()))
        self.assertEqual(sum(day[started.date().isoformat()].values()), 3)

    def test_listing_shows_age_and_reserved_count(self):
        old, _ = self.stale(i=1, n=8, age=timedelta(days=9, hours=2))
        young, _ = self.stale(i=2, n=4, age=timedelta(hours=1), status="queued")
        out = admin_ops.reservations(self.repo, {})
        by_id = {r["run_id"]: r for r in out["unsettled"]}
        self.assertEqual([r["run_id"] for r in out["unsettled"]], [old, young])
        self.assertEqual(by_id[old]["reserved_requests"], 8)
        self.assertAlmostEqual(by_id[old]["age_hours"], 9 * 24 + 2, delta=0.2)
        self.assertTrue(by_id[old]["settleable"])
        self.assertFalse(by_id[young]["settleable"])
        self.assertEqual(out["unsettled_requests"], 12)
        self.assertEqual(out["settle_min_age_hours"], 6)


# ---------------------------------------------------------------------------
# 3. Authorization on both servers
# ---------------------------------------------------------------------------

class SettlementAuthorization(unittest.TestCase):
    ROLES = ("anonymous", "starter", "pro", "label", "admin")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.storage = PersistenceService(os.path.join(self._tmp.name, "a.db"))
        self.addCleanup(self.storage.close)
        self.headers = {"anonymous": None}
        for role, plan, admin in (("starter", "free", False),
                                  ("pro", "pro", False),
                                  ("label", "label", False),
                                  ("admin", "label", True)):
            _, self.headers[role] = make_user(
                self.storage, f"{role}@settle.org", plan=plan, is_admin=admin)
        self.client = TestClient(create_app(self.storage),
                                 raise_server_exceptions=False)
        started = datetime.now(timezone.utc) - timedelta(days=9)
        for i in (1, 2):
            self.storage.record_discovery_job(_row(_rid(i), started, 8))

    def call(self, server, role, method, path, body=None):
        headers = self.headers[role]
        if server == "fastapi":
            r = self.client.request(method, path, headers=headers or {},
                                    json=body)
            return r.status_code, r.json()
        raw = json.dumps(body).encode() if body is not None else None
        return dispatch(self.storage, method, path, {}, raw, headers=headers)

    def test_only_admins_can_list_or_settle(self):
        body = {"actual_requests": 2, "reason": REASON}
        for server, run_id in (("fastapi", _rid(1)), ("stdlib", _rid(2))):
            path = f"/api/v1/admin/discovery/reservations/{run_id}/settle"
            for role in self.ROLES:
                with self.subTest(server=server, role=role):
                    want = {"anonymous": 401, "admin": 200}.get(role, 403)
                    status, _ = self.call(server, role, "GET",
                                          "/api/v1/admin/discovery/reservations")
                    self.assertEqual(status, want)
                    status, env = self.call(server, role, "POST", path, body)
                    self.assertEqual(status, want, env)
                    row = self.storage.get_discovery_job(run_id)
                    settled = row["status"] == "settled"
                    self.assertEqual(settled, role == "admin")
            records = self.storage.list_reservation_settlements()
            self.assertEqual([r["actor_email"] for r in records
                              if r["run_id"] == run_id], ["admin@settle.org"])

    def test_automation_token_cannot_settle(self):
        token = "SETTLE-TEST-AUTOMATION-TOKEN"
        with mock.patch.dict(os.environ, {"MIE_AUTOMATION_TOKEN": token}):
            for server in ("fastapi", "stdlib"):
                with self.subTest(server=server):
                    self.headers["automation"] = {
                        "Authorization": f"Bearer {token}"}
                    status, _ = self.call(
                        server, "automation", "POST",
                        f"/api/v1/admin/discovery/reservations/{_rid(1)}/settle",
                        {"actual_requests": 2, "reason": REASON})
                    self.assertIn(status, (401, 403))
        self.assertIsNone(self.storage.get_discovery_job(_rid(1))["completed_at"])

    def test_bad_input_is_a_clean_400_on_both_servers(self):
        for server in ("fastapi", "stdlib"):
            with self.subTest(server=server):
                status, env = self.call(
                    server, "admin", "POST",
                    f"/api/v1/admin/discovery/reservations/{_rid(1)}/settle",
                    {"actual_requests": 99, "reason": REASON})
                self.assertEqual(status, 400, env)
        self.assertIsNone(self.storage.get_discovery_job(_rid(1))["completed_at"])


# ---------------------------------------------------------------------------
# 4. SQLite and PostgreSQL agree (disposable PostgreSQL only)
# ---------------------------------------------------------------------------

def _parity_rows():
    return [
        _row(_rid(1), NOW - timedelta(days=40), 8, status="queued"),       # stale
        _row(_rid(2), NOW - timedelta(days=12), 5,
             completed=NOW - H168 + timedelta(hours=1)),                  # >24h run
        _row(_rid(3), NOW - H168, 7, completed=NOW - H168),               # boundary
        _row(_rid(4), NOW - H168, 1,
             completed=NOW - H168 + timedelta(microseconds=1)),           # inside
        _row(_rid(5), NOW - timedelta(days=2), 3,
             completed=NOW - timedelta(days=2)),
        _row(_rid(6), NOW - timedelta(days=2), 9,
             completed=NOW - timedelta(days=2),
             provider="djs_http_search:example"),                          # other
        _row(_rid(7), NOW - timedelta(hours=1), 2),                        # in flight
        _row(_rid(8), NOW - timedelta(days=30), 4,
             completed=NOW - timedelta(days=29)),                          # old
    ]


try:
    from tests.test_radio_pg_live import _LiveDb
except Exception:  # pragma: no cover - psycopg missing
    _LiveDb = unittest.TestCase


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class SqlitePostgresParityLive(_LiveDb):
    env = {"MIE_SERPAPI_BILLING_CYCLE_DAY": "16"}

    def setUp(self):
        super().setUp()
        self.pg = self.open_storage()
        self.lite = PersistenceService(":memory:")
        self.addCleanup(self.lite.close)

    def seed_both(self, rows):
        for r in rows:
            self.pg.record_discovery_job(r)
            self.lite.record_discovery_job(r)

    def test_budget_query_and_states_are_identical(self):
        self.seed_both(_parity_rows())
        kw = dict(started_since=(NOW - timedelta(days=6)).date().isoformat(),
                  completed_since=(NOW - H168).date().isoformat(), limit=100)
        ids = lambda rows: sorted(r["run_id"] for r in rows)   # noqa: E731
        self.assertEqual(ids(self.pg.list_discovery_jobs_for_budget(**kw)),
                         ids(self.lite.list_discovery_jobs_for_budget(**kw)))
        for at in (NOW, NOW + timedelta(hours=1), NOW + timedelta(days=9),
                   NOW + timedelta(days=60)):
            with self.subTest(at=at):
                a = sb.compute_state(self.pg, now=at).to_dict()
                b = sb.compute_state(self.lite, now=at).to_dict()
                self.assertEqual(a, b)
        state = sb.compute_state(self.pg, now=NOW)
        self.assertEqual(state.used_rolling_168h, 8 + 5 + 1 + 3 + 2)
        self.assertEqual(state.unsettled_reservations, 2)
        self.assertEqual(
            sb.compute_state(self.pg, now=NOW + timedelta(days=60))
            .used_rolling_168h, 8 + 2)

    def test_settlement_is_identical_and_append_only(self):
        import psycopg
        started = datetime.now(timezone.utc) - timedelta(days=9)
        self.seed_both([_row(_rid(1), started, 8)])
        outs = {}
        for name, store in (("pg", self.pg), ("lite", self.lite)):
            outs[name] = admin_ops.settle_reservation(
                store, ADMIN, _rid(1),
                {"actual_requests": 3, "reason": REASON})["settlement"]
        strip = lambda r: {k: v for k, v in r.items()   # noqa: E731
                           if k not in ("settlement_id", "settled_at")}
        self.assertEqual(strip(outs["pg"]), strip(outs["lite"]))
        [rec] = self.pg.list_reservation_settlements()
        self.assertEqual(rec["actual_requests"], 3)
        rows, _ = self.pg.list_admin_audit(action="discovery.reservation.settle")
        self.assertEqual(len(rows), 1)
        at = datetime.fromisoformat(outs["pg"]["settled_at"])
        self.assertEqual(sb.compute_state(self.pg, now=at).used_rolling_168h, 3)
        # The store's reads leave its connection idle in a transaction holding
        # ACCESS SHARE; end it so TRUNCATE reaches the trigger, and bound every
        # lock wait so this test can never hang.
        self.pg._conn.commit()
        self.admin.execute("SET lock_timeout = '5s'")
        for sql in ("UPDATE discovery_reservation_settlements "
                    "SET actual_requests = 0",
                    "DELETE FROM discovery_reservation_settlements",
                    "TRUNCATE discovery_reservation_settlements"):
            with self.subTest(sql=sql):
                with self.assertRaises(psycopg.Error) as ctx:
                    self.admin.execute(sql)
                self.assertIn("append-only", str(ctx.exception))
        # A late worker write never overwrites the settled row.
        self.pg.record_discovery_job(
            _row(_rid(1), started, 8, completed=datetime.now(timezone.utc)))
        row = self.pg.get_discovery_job(_rid(1))
        self.assertEqual((row["status"], row["queries_run"]), ("settled", 3))
        with self.assertRaises(admin_ops.OpError) as ctx:
            admin_ops.settle_reservation(self.pg, ADMIN, _rid(1),
                                         {"actual_requests": 1, "reason": REASON})
        self.assertEqual(ctx.exception.status, 409)

    def test_settlements_table_is_hardened(self):
        rls = self.admin.execute(
            "SELECT relrowsecurity AS on_, relforcerowsecurity AS forced "
            "FROM pg_class WHERE relname = 'discovery_reservation_settlements'"
        ).fetchone()
        self.assertEqual((rls["on_"], rls["forced"]), (True, False))
        for role in ("anon", "authenticated", "service_role"):
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                with self.subTest(role=role, priv=priv):
                    has = self.admin.execute(
                        "SELECT has_table_privilege(%s, "
                        "'discovery_reservation_settlements', %s) AS ok",
                        (role, priv)).fetchone()["ok"]
                    self.assertFalse(has)


# ---------------------------------------------------------------------------
# 5. n8n station rotation: visible failures, explicit 429 outcome
# ---------------------------------------------------------------------------

STATION = ROOT / "n8n" / "workflows" / "mie-daily-station-discovery.json"
DJ = ROOT / "n8n" / "workflows" / "mie-daily-dj-discovery.json"
PLANTED_TOKEN = "n8nAutomationTokenSecretValue0123456789ABCDEF"
PLANTED_HEX = "a1" * 32


def _workflow(path=STATION):
    return json.loads(path.read_text(encoding="utf-8"))


def _node(name, wf=None):
    for n in (wf or _workflow())["nodes"]:
        if n["name"] == name:
            return n
    raise AssertionError(f"node {name!r} missing")


def _response(status, body, message="", headers=None):
    return {"statusCode": status, "statusMessage": message,
            "headers": headers or {"content-type": "application/json"},
            "body": body}


class N8nRotationWorkflowShape(unittest.TestCase):

    def test_post_returns_full_response_and_never_continues_on_failure(self):
        post = _node("POST /api/v1/discovery/radio/rotation")
        opts = post["parameters"]["options"]
        self.assertTrue(opts["response"]["response"]["fullResponse"])
        self.assertEqual(opts["timeout"], 30000)
        # Network errors / timeouts must fail the node itself.
        self.assertNotIn("onError", post)
        self.assertFalse(post.get("continueOnFail", False))
        self.assertFalse(post.get("alwaysOutputData", False))
        self.assertNotIn("Bearer ey", json.dumps(post))   # no literal token
        self.assertEqual(
            post["parameters"]["headerParameters"]["parameters"][0]["value"],
            "=Bearer {{ $env.MIE_AUTOMATION_TOKEN }}")

    def test_wiring_blocked_branch_never_reaches_the_poll_loop(self):
        wf = _workflow()
        c = wf["connections"]
        self.assertEqual(c["POST /api/v1/discovery/radio/rotation"]["main"][0][0]["node"],
                         "Check rotation response")
        self.assertEqual(c["Check rotation response"]["main"][0][0]["node"],
                         "Rotation accepted?")
        true_branch, false_branch = c["Rotation accepted?"]["main"]
        self.assertEqual([x["node"] for x in true_branch],
                         ["Wait 30s for background job"])
        self.assertEqual([x["node"] for x in false_branch],
                         ["Blocked: budget or rate limit (no discovery)"])
        self.assertNotIn("Blocked: budget or rate limit (no discovery)", c)
        gate = _node("Rotation accepted?", wf)["parameters"]["conditions"]
        self.assertEqual(gate["conditions"][0]["rightValue"], "accepted")
        names = {n["name"] for n in wf["nodes"]}
        for target in [x["node"] for v in c.values() for out in v["main"]
                       for x in out]:
            self.assertIn(target, names)
        self.assertNotIn("Split rotation runs", names)

    def test_dj_workflow_and_schedule_unchanged(self):
        dj = _workflow(DJ)
        trigger = next(n for n in dj["nodes"]
                       if n["type"].endswith("scheduleTrigger"))
        self.assertEqual(trigger["parameters"]["rule"]["interval"][0]["expression"],
                         "0 6 * * *")
        text = DJ.read_text(encoding="utf-8")
        self.assertIn("/api/v1/discovery/jobs", text)
        self.assertNotIn("Check rotation response", text)
        station = next(n for n in _workflow()["nodes"]
                       if n["type"].endswith("scheduleTrigger"))
        self.assertEqual(station["parameters"]["rule"]["interval"][0]["expression"],
                         "0 7 * * *")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class N8nRotationResponseHandling(unittest.TestCase):
    """Runs the real 'Check rotation response' code under Node."""

    @classmethod
    def setUpClass(cls):
        code = _node("Check rotation response")["parameters"]["jsCode"]
        accepted = {"ok": True, "error": None, "data": {
            "submitted": [{"run_id": "job_" + "1" * 24, "cell": "a|b",
                           "status": "queued"},
                          {"run_id": "job_" + "2" * 24, "cell": "c|d",
                           "status": "queued"}]}}
        leak = (f"Bearer {PLANTED_TOKEN} api_key={PLANTED_HEX} "
                f"token: {PLANTED_TOKEN}")
        cases = {
            "202": [_response(202, accepted)],
            "202_string_body": [_response(202, json.dumps(accepted))],
            "202_empty": [_response(202, {"ok": True, "data": {"submitted": []}})],
            "429": [_response(429, {"ok": False, "data": None, "error": {
                "code": "spend_cap_reached",
                "message": "radio share of today's SerpAPI budget is spent"}})],
            "401": [_response(401, {"ok": False, "error": {
                "code": "unauthorized", "message": "token mismatch"}},
                headers={"authorization": f"Bearer {PLANTED_TOKEN}"})],
            "403": [_response(403, {"ok": False, "error": {
                "code": "forbidden", "message": "admin access required"}})],
            "404": [_response(404, "<html>Not Found</html>", "Not Found")],
            "500": [_response(500, {"ok": False, "error": {
                "code": "internal_error", "message": leak}})],
            "418": [_response(418, "teapot")],
            "302": [_response(302, "", "Found")],
            "network_as_data": [{"error": {"message": "ECONNREFUSED",
                                           "code": "ECONNREFUSED"}}],
            "timeout_as_data": [{"error": {"message": "timeout of 30000ms exceeded"}}],
            "none": [],
        }
        script = r"""
const code = %s;
const cases = %s;
const fn = new Function('$input', 'console', code);
const out = {};
for (const [name, items] of Object.entries(cases)) {
  const logs = [];
  const c = { log: (...a) => logs.push(a.join(' ')), warn: (...a) => logs.push(a.join(' ')),
              error: (...a) => logs.push(a.join(' ')) };
  try {
    const result = fn({ all: () => items.map((json) => ({ json })) }, c);
    out[name] = { result, error: null, logs };
  } catch (e) {
    out[name] = { result: null, error: String(e && e.message || e), logs };
  }
}
console.log(JSON.stringify(out));
""" % (json.dumps(code), json.dumps({k: v for k, v in cases.items()}))
        proc = subprocess.run(["node", "-e", script], capture_output=True,
                              text=True, encoding="utf-8", timeout=120)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        cls.out = json.loads(proc.stdout)

    def test_202_emits_one_accepted_item_per_run(self):
        for case in ("202", "202_string_body"):
            with self.subTest(case=case):
                o = self.out[case]
                self.assertIsNone(o["error"])
                self.assertEqual([i["json"]["outcome"] for i in o["result"]],
                                 ["accepted", "accepted"])
                self.assertEqual(o["result"][0]["json"]["run_id"], "job_" + "1" * 24)
                self.assertEqual(o["result"][0]["json"]["attempt"], 0)
                self.assertEqual(o["result"][1]["json"]["rotation_cell"], "c|d")

    def test_202_without_runs_fails(self):
        self.assertIn("without any submitted run", self.out["202_empty"]["error"])

    def test_429_is_an_explicit_blocked_outcome_not_success(self):
        o = self.out["429"]
        self.assertIsNone(o["error"])
        [item] = o["result"]
        self.assertEqual(item["json"]["outcome"], "blocked")
        self.assertEqual(item["json"]["http_status"], 429)
        self.assertEqual(item["json"]["error_code"], "spend_cap_reached")
        self.assertFalse(item["json"]["discovery_started"])
        self.assertNotIn("run_id", item["json"])
        self.assertTrue(any("BLOCKED" in line and "spend_cap_reached" in line
                            for line in o["logs"]))

    def test_errors_fail_visibly(self):
        expect = {"401": "MIE_AUTOMATION_TOKEN", "403": "forbidden",
                  "404": "endpoint not found", "500": "backend server error",
                  "418": "unexpected response", "302": "unexpected response"}
        for case, hint in expect.items():
            with self.subTest(case=case):
                o = self.out[case]
                self.assertIsNone(o["result"])
                self.assertIn(f"HTTP {case}", o["error"])
                self.assertIn(hint, o["error"])

    def test_network_failures_reaching_the_node_fail_visibly(self):
        for case in ("network_as_data", "timeout_as_data"):
            with self.subTest(case=case):
                self.assertIsNone(self.out[case]["result"])
                self.assertIn("no HTTP status", self.out[case]["error"])
        self.assertIn("expected one HTTP response", self.out["none"]["error"])

    def test_no_credentials_in_errors_or_logs(self):
        for name, o in self.out.items():
            with self.subTest(case=name):
                text = json.dumps(o)
                self.assertNotIn(PLANTED_TOKEN, text)
                self.assertNotIn(PLANTED_HEX, text)
        self.assertIn("[redacted]", self.out["500"]["error"])
        self.assertLessEqual(len(self.out["500"]["error"]), 500)


# ---------------------------------------------------------------------------
# 6. Settlement integrity: the SAME checks on SQLite and on PostgreSQL 17
# ---------------------------------------------------------------------------

class _IntegrityChecks:
    """Mixed into a SQLite and a live-PostgreSQL TestCase. ``self.store`` is
    the storage; ``raw_write(sql)`` runs SQL outside the application."""

    def make_fixture(self):
        self.headers = {"anonymous": None}
        for role, plan, admin in (("starter", "free", False),
                                  ("label", "label", False),
                                  ("admin", "label", True)):
            _, self.headers[role] = make_user(
                self.store, f"{role}-{os.getpid()}@integrity.org",
                plan=plan, is_admin=admin)
        self.token = "INTEGRITY-AUTOMATION-TOKEN"
        self.headers["automation"] = {"Authorization": f"Bearer {self.token}"}
        self.client = TestClient(create_app(self.store),
                                 raise_server_exceptions=False)
        self.started = datetime.now(timezone.utc) - timedelta(days=9)
        for i in range(1, 9):
            self.store.record_discovery_job(_row(_rid(i), self.started, 8))

    def call(self, server, role, run_id, body):
        path = f"/api/v1/admin/discovery/reservations/{run_id}/settle"
        headers = self.headers[role]
        with mock.patch.dict(os.environ, {"MIE_AUTOMATION_TOKEN": self.token}):
            if server == "fastapi":
                r = self.client.post(path, headers=headers or {}, json=body)
                return r.status_code, r.json()
            return dispatch(self.store, "POST", path, {},
                            json.dumps(body).encode(), headers=headers)

    def body(self, n, reason=REASON):
        return {"actual_requests": n, "reason": reason}

    def unsettled(self, run_id):
        row = self.store.get_discovery_job(run_id)
        return not row.get("completed_at") and row["status"] != "settled"

    def records(self, run_id=None):
        return [r for r in self.store.list_reservation_settlements(limit=100)
                if run_id is None or r["run_id"] == run_id]

    # -- authorization ----------------------------------------------------------

    def test_only_authenticated_admin_sessions_can_settle(self):
        for server, run_id in (("fastapi", _rid(1)), ("stdlib", _rid(2))):
            for role, want in (("anonymous", 401), ("automation", (401, 403)),
                               ("starter", 403), ("label", 403)):
                with self.subTest(server=server, role=role):
                    status, env = self.call(server, role, run_id, self.body(2))
                    self.assertIn(status, want if isinstance(want, tuple)
                                  else (want,), env)
                    self.assertTrue(self.unsettled(run_id))
                    self.assertEqual(self.records(run_id), [])
            with self.subTest(server=server, role="admin"):
                status, env = self.call(server, "admin", run_id, self.body(2))
                self.assertEqual(status, 200, env)
                self.assertFalse(self.unsettled(run_id))

    # -- once only, late completion -------------------------------------------

    def test_a_job_can_be_settled_only_once(self):
        for server in ("fastapi", "stdlib"):
            with self.subTest(server=server):
                run_id = _rid(3) if server == "fastapi" else _rid(4)
                self.assertEqual(self.call(server, "admin", run_id,
                                           self.body(2))[0], 200)
                status, env = self.call(server, "admin", run_id, self.body(1))
                self.assertEqual(status, 409, env)
                self.assertEqual(env["error"]["code"], "already_finished")
                [rec] = self.records(run_id)
                self.assertEqual(rec["actual_requests"], 2)
                self.assertEqual(self.store.get_discovery_job(run_id)
                                 ["queries_run"], 2)

    def test_late_completion_cannot_overwrite_a_settlement(self):
        self.assertEqual(self.call("stdlib", "admin", _rid(5),
                                   self.body(3))[0], 200)
        for status in ("completed", "failed", "running"):
            with self.subTest(late=status):
                self.store.record_discovery_job(_row(
                    _rid(5), self.started, 8, status=status,
                    completed=(datetime.now(timezone.utc)
                               if status != "running" else None)))
                row = self.store.get_discovery_job(_rid(5))
                self.assertEqual((row["status"], row["queries_run"]),
                                 ("settled", 3))

    # -- counts and reason --------------------------------------------------------

    def test_zero_is_valid_above_reservation_and_bad_reason_refused(self):
        run_id = _rid(6)
        for body in (self.body(9), self.body(-1), self.body("2"),
                     self.body(True), {"reason": REASON},
                     self.body(2, reason=""), self.body(2, reason="short"),
                     {"actual_requests": 2}):
            with self.subTest(body=body):
                status, env = self.call("fastapi", "admin", run_id, body)
                self.assertEqual(status, 400, env)
                self.assertTrue(self.unsettled(run_id))
        status, env = self.call("stdlib", "admin", run_id, self.body(0))
        self.assertEqual(status, 200, env)
        self.assertEqual(env["data"]["settlement"]["actual_requests"], 0)
        self.assertEqual(self.store.get_discovery_job(run_id)["queries_run"], 0)

    # -- record contents, immutability, accounting -----------------------------

    def test_record_contents_and_immutability(self):
        status, env = self.call("fastapi", "admin", _rid(7), self.body(4))
        self.assertEqual(status, 200, env)
        [rec] = self.records(_rid(7))
        admin = self.store.auth_get_user_by_email(
            f"admin-{os.getpid()}@integrity.org")
        self.assertEqual(rec["actor_email"], admin["email"])
        self.assertEqual(rec["actor_id"], admin["user_id"])
        self.assertEqual((rec["reserved_requests"], rec["actual_requests"]),
                         (8, 4))
        self.assertEqual(rec["reason"], REASON)
        self.assertEqual(rec["started_at"], self.started.isoformat())
        self.assertEqual(rec["prior_status"], "running")
        settled_at = datetime.fromisoformat(rec["settled_at"])
        self.assertLess(abs((datetime.now(timezone.utc) - settled_at)
                            .total_seconds()), 120)
        audit, _ = self.store.list_admin_audit(
            action="discovery.reservation.settle")
        mine = [a for a in audit if a["target_id"] == _rid(7)]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["actor_email"], admin["email"])
        for sql in self.immutability_sql():
            with self.subTest(sql=sql):
                with self.assertRaises(Exception) as ctx:
                    self.raw_write(sql)
                self.assertIn("append-only", str(ctx.exception))
        [again] = self.records(_rid(7))
        self.assertEqual(again, rec)

    def test_rolling_window_after_settlement(self):
        now = datetime.now(timezone.utc)
        before = sb.compute_state(self.store, now=now)
        self.assertEqual(before.used_rolling_168h, 8 * 8)
        self.assertEqual(before.unsettled_reservations, 8)
        self.assertTrue(before.blocked_until_settled)
        status, env = self.call("stdlib", "admin", _rid(8), self.body(1))
        self.assertEqual(status, 200, env)
        at = datetime.fromisoformat(env["data"]["settlement"]["settled_at"])
        state = sb.compute_state(self.store, now=at)
        self.assertEqual(state.used_rolling_168h, 7 * 8 + 1)
        self.assertEqual(state.unsettled_reservations, 7)
        later = sb.compute_state(self.store, now=at + H168)
        self.assertEqual(later.used_rolling_168h, 7 * 8)   # settled row left
        self.assertEqual(sb.compute_state(
            self.store, now=at + H168 - timedelta(microseconds=1)
        ).used_rolling_168h, 7 * 8 + 1)


class SettlementIntegritySqlite(_IntegrityChecks, _Store):

    def setUp(self):
        super().setUp()
        self.store = self.repo
        self.make_fixture()

    def immutability_sql(self):
        return ("UPDATE discovery_reservation_settlements SET reason = 'x'",
                "DELETE FROM discovery_reservation_settlements")

    def raw_write(self, sql):
        with self.store._lock, self.store._conn:
            self.store._conn.execute(sql)


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class SettlementIntegrityPostgresLive(_IntegrityChecks, _LiveDb):

    def setUp(self):
        super().setUp()
        self.store = self.open_storage()
        self.make_fixture()

    def immutability_sql(self):
        return ("UPDATE discovery_reservation_settlements SET reason = 'x'",
                "DELETE FROM discovery_reservation_settlements",
                "TRUNCATE discovery_reservation_settlements")

    def raw_write(self, sql):
        import psycopg
        self.store._conn.commit()           # end the store's read transaction
        self.admin.execute("SET lock_timeout = '5s'")
        try:
            self.admin.execute(sql)
        except psycopg.Error as exc:
            raise RuntimeError(str(exc)) from exc


# ---------------------------------------------------------------------------
# 7. Migrations: SQLite v22 on an existing database, PostgreSQL 0022 + 0023
# ---------------------------------------------------------------------------

def _sqlite_at(version: int, path: str):
    from database import schema
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    for v, sql in schema.MIGRATIONS:
        if v <= version:
            schema._apply_one_migration(conn, v, sql)
    return conn


class SqliteV22UpgradesAnExistingDatabase(unittest.TestCase):
    """A real v21 database with ledger rows receives every v22 change."""

    def test_v21_to_v22_with_existing_rows(self):
        from database import schema
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "v21.db")
        conn = _sqlite_at(21, path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 21)
        cols_before = [r["name"] for r in
                       conn.execute("PRAGMA table_info(discovery_jobs)")]
        old = datetime.now(timezone.utc) - timedelta(days=30)
        rows = [(_rid(1), "radio", "{}", None, "running", 8, old.isoformat(), ""),
                (_rid(2), "dj", "{}", "serpapi_google", "completed", 3,
                 old.isoformat(), (old + timedelta(hours=1)).isoformat())]
        conn.executemany(
            "INSERT INTO discovery_jobs (run_id, organization_type, config, "
            "provider, status, queries_run, started_at, completed_at) "
            "VALUES (?,?,?,?,?,?,?,?)", rows)
        conn.commit()
        self.assertIsNone(conn.execute(
            "SELECT name FROM sqlite_master WHERE name = "
            "'discovery_reservation_settlements'").fetchone())

        self.assertEqual(schema.apply_migrations(conn), 22)
        self.assertEqual(schema.apply_migrations(conn), 22)     # re-run: no-op
        objects = {r["name"]: r["type"] for r in conn.execute(
            "SELECT name, type FROM sqlite_master")}
        for name, kind in (("discovery_reservation_settlements", "table"),
                           ("idx_reservation_settlements_settled", "index"),
                           ("idx_discovery_jobs_unfinished", "index"),
                           ("idx_discovery_jobs_completed", "index"),
                           ("trg_reservation_settlements_no_update", "trigger"),
                           ("trg_reservation_settlements_no_delete", "trigger")):
            self.assertEqual(objects.get(name), kind, name)
        # The existing ledger table is untouched (v22 needs no new column)
        # and every row survives.
        self.assertEqual([r["name"] for r in
                          conn.execute("PRAGMA table_info(discovery_jobs)")],
                         cols_before)
        got = [tuple(r) for r in conn.execute(
            "SELECT run_id, organization_type, config, provider, status, "
            "queries_run, started_at, completed_at FROM discovery_jobs "
            "ORDER BY run_id")]
        self.assertEqual(got, rows)
        settle_cols = {r["name"]: r for r in conn.execute(
            "PRAGMA table_info(discovery_reservation_settlements)")}
        self.assertEqual(set(settle_cols), {
            "settlement_id", "run_id", "organization_type", "prior_status",
            "started_at", "reserved_requests", "actual_requests", "actor_id",
            "actor_email", "reason", "settled_at"})
        conn.close()

        # The upgraded database works end to end: budget + settlement.
        with mock.patch.dict(os.environ, ENV):
            store = PersistenceService(path)
            self.addCleanup(store.close)
            self.assertEqual(store.version, 22)
            self.assertEqual(sb.compute_state(store).unsettled_reservations, 1)
            out = admin_ops.settle_reservation(
                store, ADMIN, _rid(1), {"actual_requests": 5, "reason": REASON})
            self.assertEqual(out["settlement"]["reserved_requests"], 8)
            self.assertEqual(sb.compute_state(store).unsettled_reservations, 0)
            with self.assertRaises(sqlite3.DatabaseError):
                with store._lock, store._conn:
                    store._conn.execute(
                        "DELETE FROM discovery_reservation_settlements")


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class PostgresMigrations0022And0023Live(_LiveDb):

    def names(self, sql, *params):
        return {r["n"] for r in self.admin.execute(sql, params).fetchall()}

    def assert_0023_objects(self):
        self.assertTrue({"idx_discovery_jobs_unfinished",
                         "idx_discovery_jobs_completed",
                         "idx_reservation_settlements_settled"} <= self.names(
            "SELECT indexname AS n FROM pg_indexes WHERE schemaname='public'"))
        self.assertEqual(self.names(
            "SELECT tgname AS n FROM pg_trigger WHERE NOT tgisinternal AND "
            "tgrelid = 'discovery_reservation_settlements'::regclass"),
            {"trg_reservation_settlements_no_update_delete",
             "trg_reservation_settlements_no_truncate"})
        pred = self.admin.execute(
            "SELECT indexdef FROM pg_indexes WHERE indexname = "
            "'idx_discovery_jobs_unfinished'").fetchone()["indexdef"]
        self.assertIn("completed_at IS NULL", pred)
        for table in ("serpapi_usage", "serpapi_query_cache",
                      "discovery_reservation_settlements"):
            rls = self.admin.execute(
                "SELECT relrowsecurity AS on_, relforcerowsecurity AS f "
                "FROM pg_class WHERE relname = %s", (table,)).fetchone()
            self.assertEqual((rls["on_"], rls["f"]), (True, False), table)
            for role in ("anon", "authenticated", "service_role"):
                self.assertFalse(self.admin.execute(
                    "SELECT has_table_privilege(%s, %s, "
                    "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE') AS ok",
                    (role, table)).fetchone()["ok"], (role, table))
        for role in ("anon", "authenticated", "service_role"):
            self.assertFalse(self.admin.execute(
                "SELECT has_function_privilege(%s, "
                "'mie_reservation_settlements_append_only()', 'EXECUTE') AS ok",
                (role,)).fetchone()["ok"], role)

    def test_fresh_install_and_rerun(self):
        from database.schema_migrations import apply_pg_migrations
        storage = self.open_storage()
        self.assertEqual(storage.version, 23)
        self.assert_0023_objects()
        storage.close()
        again = self.open_storage()                     # re-run on startup
        self.assertEqual(again.version, 23)
        self.assertEqual(apply_pg_migrations(again._conn), 23)   # and directly
        count = self.admin.execute(
            "SELECT count(*) AS n FROM schema_migrations WHERE version >= 22"
        ).fetchone()["n"]
        self.assertEqual(count, 2)
        self.assert_0023_objects()

    def test_upgrade_from_0021_with_existing_discovery_rows(self):
        from database.pg_store import PostgresStorage
        through_0021 = [m for m in load_pg_migrations_all() if m[0] <= 21]
        with mock.patch("database.schema_migrations.load_pg_migrations",
                        return_value=through_0021):
            old = PostgresStorage(dsn=self.dsn)
        old_start = datetime.now(timezone.utc) - timedelta(days=20)
        try:
            self.assertEqual(old.version, 21)
            old.record_discovery_job(_row(_rid(1), old_start, 8))   # stranded
            old.record_discovery_job(_row(
                _rid(2), old_start, 5,
                completed=old_start + timedelta(hours=2)))
            old.record_discovery_job(_row(
                _rid(3), datetime.now(timezone.utc) - timedelta(days=1), 2,
                completed=datetime.now(timezone.utc) - timedelta(hours=20)))
        finally:
            old.close()
        before = self.admin.execute(
            "SELECT * FROM discovery_jobs ORDER BY run_id").fetchall()
        self.assertIsNone(self.admin.execute(
            "SELECT to_regclass('discovery_reservation_settlements') AS t"
        ).fetchone()["t"])

        storage = self.open_storage()               # applies 0022 and 0023
        self.assertEqual(storage.version, 23)
        self.assertEqual(self.admin.execute(
            "SELECT * FROM discovery_jobs ORDER BY run_id").fetchall(), before)
        self.assert_0023_objects()
        state = sb.compute_state(storage)
        self.assertEqual(state.unsettled_reservations, 1)
        self.assertEqual(state.used_rolling_168h, 8 + 2)
        out = admin_ops.settle_reservation(
            storage, ADMIN, _rid(1), {"actual_requests": 6, "reason": REASON})
        self.assertEqual(out["settlement"]["reserved_requests"], 8)
        self.assertEqual(sb.compute_state(storage).unsettled_reservations, 0)
        storage.close()
        rerun = self.open_storage()
        self.assertEqual(rerun.version, 23)
        self.assertEqual(len(rerun.list_reservation_settlements()), 1)


def load_pg_migrations_all():
    from database.schema_migrations import load_pg_migrations
    return load_pg_migrations()


if __name__ == "__main__":
    unittest.main()
