"""Radio Station Intelligence v2 against a REAL PostgreSQL server.

Skipped unless ``MIE_TEST_PG_DSN`` points at a DISPOSABLE database (see
``tests/_db_safety.py``; production and hosted DSNs are refused). Every test
creates its own throwaway database on that server and drops it afterwards, so:

* migrations run from scratch (or from a 0021 snapshot) on a clean catalog;
* the background worker's ``storage.clone()`` (which reconnects by DSN, without
  a schema search_path) lands in the same isolated database;
* the SerpAPI spend advisory lock (database-scoped) never collides with
  another test.

No SerpAPI request is made: searches go to an in-memory fake web and the
Account API to a fake fetcher. Independent-process tests start separate
Python interpreters (``tests/_pg_spend_worker.py``) that share only the
database.

Covers: migration 0022 (columns, tables, RLS, revoked API-role access,
idempotence, upgrade from 0021), every new PostgreSQL storage method, the
spend advisory lock (reservation, contention, timeouts, lost and replaced
connections, Account API outside the lock), the daily / rolling-window /
billing-cycle limits across processes, and radio / DJ failed-run accounting
including background jobs and the instant DJ search.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from database.schema_migrations import load_pg_migrations
from discovery import serpapi_budget as sb
from discovery import spend
from tests._db_safety import SKIP_REASON, OfflineAccountFetcher, pg_test_dsn
from tests.test_spend_safety import _AccountFetcher, _account_body, _serp_calls
from tests.test_station_research import (
    SERPAPI_API_KEY_ENV,
    SERPAPI_KEY,
    _Web,
    _station_pages,
)

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_0022 = (ROOT / "database" / "migrations" / "postgres"
                  / "0022_radio_intelligence.sql")
API_ROLES = ("anon", "authenticated", "service_role")
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE",
              "REFERENCES", "TRIGGER")
TOKEN = "PG-LIVE-AUTOMATION-TOKEN"
AUTO = {"Authorization": "Bearer " + TOKEN}

BUDGET_ENV = {
    # The real limits: daily 8 and weekly 56 are the code defaults (blank);
    # 250 per billing cycle comes from the env fallback (the Account API is
    # offline in tests) unless a test supplies an Account API snapshot.
    "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
    "MIE_SERPAPI_BILLING_CYCLE_DAY": "",
    "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "",
    "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "",
    "MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
    "MIE_SERPAPI_RESERVE": "0",
    "MIE_SPEND_LOCK_TIMEOUT_SECONDS": "",
}


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class _LiveDb(unittest.TestCase):
    """A fresh database per test on the disposable PostgreSQL server."""

    env: dict = {}

    def setUp(self):
        import psycopg
        from psycopg.conninfo import make_conninfo
        from psycopg.rows import dict_row

        from tests.test_phase1_risk_fixes import supabase_like_schema

        base = pg_test_dsn()
        self.dbname = "mie_it_" + uuid.uuid4().hex[:12]
        with psycopg.connect(base, autocommit=True) as server:
            server.execute(f'CREATE DATABASE "{self.dbname}"')
        self.addCleanup(self._drop_database, base)
        self.dsn = make_conninfo(base, dbname=self.dbname)
        # Supabase-like grants BEFORE migrations create anything, so the
        # revocations in 0021/0022 are actually exercised.
        with psycopg.connect(self.dsn, autocommit=True) as tuple_admin:
            self.roles = supabase_like_schema(tuple_admin, "public")
        self.admin = psycopg.connect(self.dsn, autocommit=True,
                                     row_factory=dict_row)
        self.addCleanup(self.admin.close)

        values = dict(BUDGET_ENV)
        values[SERPAPI_API_KEY_ENV] = SERPAPI_KEY
        values["MIE_AUTOMATION_TOKEN"] = TOKEN
        values.update(self.env)
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)
        sb.set_account_fetcher(OfflineAccountFetcher())
        self.addCleanup(sb.set_account_fetcher, OfflineAccountFetcher())
        self._n = 0

    def _drop_database(self, base):
        import psycopg
        with psycopg.connect(base, autocommit=True) as server:
            server.execute(
                f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    def open_storage(self):
        from database.pg_store import PostgresStorage
        storage = PostgresStorage(dsn=self.dsn)
        self.addCleanup(storage.close)
        return storage

    # -- helpers -------------------------------------------------------------

    def seed(self, storage, when, n, org="dj"):
        self._n += 1
        if isinstance(when, date) and not isinstance(when, datetime):
            when = datetime(when.year, when.month, when.day, 10,
                            tzinfo=timezone.utc)
        stamp = when.isoformat()
        storage.record_discovery_job({
            "run_id": f"job_seed{self._n:020x}", "organization_type": org,
            "config": {}, "provider": spend.SPEND_PROVIDER,
            "status": "completed", "queries_run": n, "candidates_found": 0,
            "records_ingested": 0, "duplicates": 0, "failures": 0,
            "error": None, "started_at": stamp, "completed_at": stamp})

    def jobs(self):
        return self.admin.execute(
            "SELECT run_id, organization_type, provider, status, queries_run, "
            "started_at FROM discovery_jobs ORDER BY started_at").fetchall()

    def advisory_holders(self) -> list[int]:
        from database.pg_store import PostgresStorage
        key = PostgresStorage._SPEND_LOCK_KEY
        return [r["pid"] for r in self.admin.execute(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND database = (SELECT oid FROM pg_database "
            "                WHERE datname = current_database()) "
            "AND ((classid::bigint << 32) | objid::bigint) = %s",
            (key,)).fetchall()]


def _queued(run_id, n, org="radio"):
    return {"run_id": run_id, "organization_type": org, "config": {},
            "provider": None, "status": "queued", "queries_run": n,
            "candidates_found": 0, "records_ingested": 0, "duplicates": 0,
            "failures": 0, "error": None,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None}


# ---------------------------------------------------------------------------
# 1. Migration 0022 on a real PostgreSQL server
# ---------------------------------------------------------------------------

class Migration0022Live(_LiveDb):

    def columns(self, table):
        return {r["column_name"]: r for r in self.admin.execute(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,)).fetchall()}

    def test_fresh_install_applies_every_migration_through_0022(self):
        storage = self.open_storage()
        self.assertEqual(storage.version, load_pg_migrations()[-1][0])
        # 0024 (key cutovers) is the latest; 0022 and 0023 precede it.
        self.assertEqual(storage.version, 24)
        names = [r["filename"] for r in self.admin.execute(
            "SELECT filename FROM schema_migrations ORDER BY version")]
        self.assertEqual(len(names), len(load_pg_migrations()))
        self.assertEqual(names[-3:], [
            "0022_radio_intelligence.sql",
            "0023_discovery_reservation_settlements.sql",
            "0024_serpapi_key_cutovers.sql"])

    def test_expected_columns_tables_and_indexes(self):
        self.open_storage()
        org = self.columns("organizations")
        for name, kind in (("intelligence_assessment", "jsonb"),
                           ("assessment_status", "text"),
                           ("assessed_at", "text")):
            self.assertIn(name, org)
            self.assertEqual(org[name]["data_type"], kind)
            self.assertEqual(org[name]["is_nullable"], "YES")
            self.assertIsNone(org[name]["column_default"])
        usage = self.columns("serpapi_usage")
        self.assertEqual(set(usage), {
            "usage_id", "occurred_at", "day", "category", "run_id",
            "query_hash", "rotation_cell", "attempt", "outcome",
            "http_status", "error_kind"})
        for required in ("usage_id", "occurred_at", "day", "category",
                         "query_hash", "attempt", "outcome"):
            self.assertEqual(usage[required]["is_nullable"], "NO", required)
        cache = self.columns("serpapi_query_cache")
        self.assertEqual(set(cache), {"cache_key", "query", "params",
                                      "results", "fetched_at", "expires_at"})
        self.assertEqual(cache["params"]["data_type"], "jsonb")
        self.assertEqual(cache["results"]["data_type"], "jsonb")
        indexes = {r["indexname"] for r in self.admin.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
        for index in ("idx_organizations_assessment_status",
                      "idx_serpapi_usage_day", "idx_serpapi_usage_cell",
                      "idx_serpapi_cache_expires", "serpapi_usage_pkey",
                      "serpapi_query_cache_pkey"):
            self.assertIn(index, indexes)

    def test_outcome_check_constraint_is_enforced(self):
        import psycopg
        self.open_storage()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute(
                "INSERT INTO serpapi_usage (usage_id, occurred_at, day, "
                "category, query_hash, outcome) VALUES "
                "('u1', 'x', '2026-12-21', 'radio', 'h', 'free_lunch')")

    def test_rls_enabled_not_forced_on_every_table(self):
        self.open_storage()
        rows = self.admin.execute(
            "SELECT c.relname, c.relrowsecurity AS rls, "
            "c.relforcerowsecurity AS forced FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')").fetchall()
        names = {r["relname"] for r in rows}
        self.assertIn("serpapi_usage", names)
        self.assertIn("serpapi_query_cache", names)
        for row in rows:
            with self.subTest(table=row["relname"]):
                self.assertEqual((row["rls"], row["forced"]), (True, False))
        policies = self.admin.execute(
            "SELECT count(*) AS n FROM pg_policies WHERE tablename IN "
            "('serpapi_usage', 'serpapi_query_cache')").fetchone()["n"]
        self.assertEqual(policies, 0)   # deny by default for API roles

    def test_api_roles_and_public_hold_no_privilege_on_any_table(self):
        self.open_storage()
        self.assertEqual(sorted(self.roles), sorted(API_ROLES),
                         "the disposable server must have the Supabase roles")
        tables = [r["relname"] for r in self.admin.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace WHERE n.nspname = 'public' "
            "AND c.relkind IN ('r', 'p')")]
        for role in list(API_ROLES) + ["public"]:
            for table in tables:
                for priv in PRIVILEGES:
                    with self.subTest(role=role, table=table, privilege=priv):
                        self.assertFalse(self.admin.execute(
                            "SELECT has_table_privilege(%s, %s, %s) AS ok",
                            (role, f"public.{table}", priv)).fetchone()["ok"])

    def test_api_roles_cannot_read_or_write_the_new_tables(self):
        import psycopg
        storage = self.open_storage()
        storage.put_serpapi_cache({
            "cache_key": "k1", "query": "q", "params": {}, "results": [],
            "fetched_at": "2026-12-21T00:00:00+00:00",
            "expires_at": "2027-01-21T00:00:00+00:00"})
        for role in API_ROLES:
            for sql in ("SELECT count(*) FROM serpapi_usage",
                        "SELECT count(*) FROM serpapi_query_cache",
                        "INSERT INTO serpapi_query_cache VALUES "
                        "('k2','q','{}','[]','x','y')"):
                with self.subTest(role=role, sql=sql):
                    with psycopg.connect(self.dsn) as conn:
                        conn.execute(f'SET ROLE "{role}"')
                        with self.assertRaises(
                                psycopg.errors.InsufficientPrivilege):
                            conn.execute(sql)
                        conn.rollback()

    def test_rls_hides_rows_even_if_a_grant_is_added_back(self):
        import psycopg
        storage = self.open_storage()
        storage.put_serpapi_cache({
            "cache_key": "k1", "query": "q", "params": {}, "results": [],
            "fetched_at": "x", "expires_at": "y"})
        with psycopg.connect(self.dsn) as conn:
            conn.execute("GRANT SELECT ON serpapi_query_cache TO authenticated")
            conn.execute("SET ROLE authenticated")
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM serpapi_query_cache").fetchone()[0], 0)
            conn.rollback()   # the GRANT is rolled back too

    def test_rerun_is_idempotent_and_keeps_data(self):
        storage = self.open_storage()
        storage.record_serpapi_usage({
            "usage_id": "u1", "occurred_at": "2026-12-21T09:00:00+00:00",
            "day": "2026-12-21", "category": "radio", "query_hash": "h",
            "outcome": "live_ok"})
        storage.put_serpapi_cache({
            "cache_key": "k1", "query": "q", "params": {"gl": "us"},
            "results": [{"link": "https://a.example/"}],
            "fetched_at": "x", "expires_at": "y"})
        sql = MIGRATION_0022.read_text(encoding="utf-8")
        for _ in range(2):
            with storage._lock:
                storage._conn.execute(sql)
                storage._conn.commit()
        self.assertEqual(self.admin.execute(
            "SELECT count(*) AS n FROM serpapi_usage").fetchone()["n"], 1)
        self.assertEqual(storage.get_serpapi_cache("k1", "a")["results"],
                         [{"link": "https://a.example/"}])
        self.assertEqual(self.admin.execute(
            "SELECT count(*) AS n FROM schema_migrations "
            "WHERE version = 22").fetchone()["n"], 1)

    def test_upgrade_from_0021_keeps_existing_rows_and_behaviour(self):
        from database.pg_store import PostgresStorage
        through_0021 = [m for m in load_pg_migrations() if m[0] <= 21]
        with mock.patch("database.schema_migrations.load_pg_migrations",
                        return_value=through_0021):
            old = PostgresStorage(dsn=self.dsn)
        try:
            self.assertEqual(old.version, 21)
            self.assertNotIn("assessment_status",
                             self.columns("organizations"))
            self._insert_legacy_station()
            self.seed(old, datetime.now(timezone.utc), 3)
        finally:
            old.close()
        before = self.admin.execute(
            "SELECT * FROM organizations ORDER BY identity_key").fetchall()

        storage = self.open_storage()          # applies 0022 to 0024 only
        self.assertEqual(storage.version, 24)
        self.assertEqual([r["version"] for r in self.admin.execute(
            "SELECT version FROM schema_migrations WHERE version > 21 "
            "ORDER BY version")], [22, 23, 24])
        after = self.admin.execute(
            "SELECT * FROM organizations ORDER BY identity_key").fetchall()
        self.assertEqual(len(after), len(before))
        for old_row, new_row in zip(before, after):
            for key, value in old_row.items():
                self.assertEqual(new_row[key], value, key)
            self.assertIsNone(new_row["intelligence_assessment"])
            self.assertIsNone(new_row["assessment_status"])
            self.assertIsNone(new_row["assessed_at"])
        station = storage.get_station("domain:legacy.example")
        self.assertIsNotNone(station)
        self.assertIsNone(station.get("intelligence_assessment"))
        # The pre-upgrade ledger row still counts against today's budget.
        state = sb.compute_state(storage, use_account=False)
        self.assertEqual(sum(state.used_today.values()), 3)

    def _insert_legacy_station(self):
        cols = self.admin.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'organizations' "
            "AND is_nullable = 'NO' AND column_default IS NULL").fetchall()
        values = {"identity_key": "domain:legacy.example"}
        filler = {"text": "legacy", "jsonb": "{}", "integer": 0,
                  "bigint": 0, "boolean": False, "double precision": 0.0,
                  "timestamp with time zone": "2026-12-01T00:00:00+00:00"}
        for col in cols:
            values.setdefault(col["column_name"], filler[col["data_type"]])
        values.setdefault("name", "Legacy FM")
        names = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        self.admin.execute(f"INSERT INTO organizations ({names}) "
                           f"VALUES ({marks})", list(values.values()))


# ---------------------------------------------------------------------------
# 2. New PostgreSQL storage methods
# ---------------------------------------------------------------------------

class StorageMethodsLive(_LiveDb):

    def setUp(self):
        super().setUp()
        self.storage = self.open_storage()

    def _radio_run(self, web):
        from discovery.jobs import run_discovery_job
        return run_discovery_job(self.storage, {
            "organization_type": "radio", "query": "community radio",
            "limit": 25}, fetcher=web)

    def test_successful_radio_run_end_to_end(self):
        web = _Web(pages=_station_pages())
        report = self._radio_run(web)
        searched = _serp_calls(web)
        self.assertGreater(searched, 0)
        # Same terminal state as the SQLite backend with this fake web (one
        # page the fixture does not serve is an honest per-page failure).
        self.assertIn(report["status"], ("completed", "completed_with_failures"))
        self.assertGreaterEqual(report["records_ingested"], 1)
        [row] = [r for r in self.jobs() if r["run_id"] == report["run_id"]]
        self.assertEqual(row["status"], report["status"])
        self.assertEqual(row["queries_run"], searched)     # reservation replaced
        self.assertEqual(row["provider"], spend.SPEND_PROVIDER)
        # Metering (serpapi_usage), assessment columns and cache rows written.
        mtd = self.storage.serpapi_usage_summary(
            since_day="2000-01-01")["month_to_date"]["radio"]
        self.assertEqual(mtd["live_attempts"], searched)
        station = self.storage.get_station("domain:kqxr.example")
        self.assertIsInstance(station["intelligence_assessment"], dict)
        self.assertIsNotNone(station["assessment_status"])
        self.assertIsNotNone(station["assessed_at"])
        cached = self.admin.execute(
            "SELECT count(*) AS n FROM serpapi_query_cache").fetchone()["n"]
        self.assertGreater(cached, 0)
        dump = json.dumps([dict(r) for r in self.admin.execute(
            "SELECT * FROM serpapi_query_cache").fetchall()], default=str)
        self.assertNotIn(SERPAPI_KEY, dump)
        dump = json.dumps([dict(r) for r in self.admin.execute(
            "SELECT * FROM serpapi_usage").fetchall()], default=str)
        self.assertNotIn(SERPAPI_KEY, dump)

        # The day is now spent (8 of 8): a further dispatcher run is refused
        # before any provider call, even though the cache could serve it.
        with self.assertRaises(spend.SpendCapExceeded):
            self._radio_run(_Web(pages=_station_pages()))
        # The runner itself (as the existing SQLite cache test does) is served
        # from the PostgreSQL cache at zero cost.
        from discovery.radio.jobs import run_radio_discovery_job
        web2 = _Web(pages=_station_pages())
        report2 = run_radio_discovery_job(
            self.storage, {"query": "community radio", "limit": 25},
            fetcher=web2)
        self.assertEqual(_serp_calls(web2), 0)
        self.assertGreater(report2["cache_hits"], 0)
        self.assertEqual(report2["queries_run"], 0)
        mtd2 = self.storage.serpapi_usage_summary(
            since_day="2000-01-01")["month_to_date"]["radio"]
        self.assertEqual(mtd2.get("cache_hit"), report2["cache_hits"])
        self.assertEqual(mtd2["live_attempts"], searched)

    def test_assessment_and_meta_key_methods(self):
        self._radio_run(_Web(pages=_station_pages()))
        key = "domain:kqxr.example"
        ok = self.storage.set_station_assessment(
            key, {"score": {"total": 42}}, "review", "2026-12-21T10:00:00+00:00")
        self.assertTrue(ok)
        self.assertFalse(self.storage.set_station_assessment(
            "domain:missing.example", {}, "review", "x"))
        station = self.storage.get_station(key)
        self.assertEqual(station["intelligence_assessment"],
                         {"score": {"total": 42}})
        self.assertEqual(station["assessment_status"], "review")
        self.assertTrue(self.storage.set_station_meta_key(
            key, "reverify", {"at": "2026-12-21"}))
        meta = self.admin.execute(
            "SELECT raw_metadata FROM organizations WHERE identity_key = %s",
            (key,)).fetchone()["raw_metadata"]
        self.assertEqual(meta["reverify"], {"at": "2026-12-21"})
        self.assertTrue(self.storage.set_station_meta_key(key, "reverify", None))
        meta = self.admin.execute(
            "SELECT raw_metadata FROM organizations WHERE identity_key = %s",
            (key,)).fetchone()["raw_metadata"]
        self.assertNotIn("reverify", meta)
        self.assertFalse(self.storage.set_station_meta_key(
            "domain:missing.example", "k", {"v": 1}))
        rows = self.storage.list_station_assessment_rows()
        self.assertIn(key, [r["identity_key"] for r in rows])
        [mine] = [r for r in rows if r["identity_key"] == key]
        self.assertIn("visibility_tier", mine)
        # The reassessment CLI's dry run reads the same rows on PostgreSQL.
        from discovery.radio import reassess
        report = reassess.dry_run_report(self.storage)
        self.assertIsInstance(report, dict)

    def test_usage_summary_and_cells_match_sqlite(self):
        from database.service import PersistenceService
        lite = PersistenceService(":memory:")
        self.addCleanup(lite.close)
        rows = []
        for i, (day, cat, outcome, cell) in enumerate([
                ("2026-12-01", "radio", "live_ok", "a|US"),
                ("2026-12-01", "radio", "retry", "a|US"),
                ("2026-12-02", "radio", "live_error", "b|US"),
                ("2026-12-02", "dj", "live_ok", None),
                ("2026-12-03", "radio", "cache_hit", "a|US")]):
            rows.append({"usage_id": f"u{i}",
                         "occurred_at": f"{day}T0{i}:00:00+00:00",
                         "day": day, "category": cat, "run_id": "job_x",
                         "query_hash": f"h{i}", "rotation_cell": cell,
                         "attempt": i % 2, "outcome": outcome,
                         "http_status": 200, "error_kind": None})
        for row in rows:
            self.storage.record_serpapi_usage(row)
            lite.record_serpapi_usage(row)
        self.assertEqual(self.storage.serpapi_usage_summary("2026-12-02"),
                         lite.serpapi_usage_summary("2026-12-02"))
        self.assertEqual(self.storage.serpapi_usage_summary("2000-01-01"),
                         lite.serpapi_usage_summary("2000-01-01"))
        self.assertEqual(self.storage.serpapi_cells_last_used(),
                         lite.serpapi_cells_last_used())
        self.assertEqual(self.storage.serpapi_cells_last_used()["a|US"],
                         "2026-12-03T04:00:00+00:00")

    def test_query_cache_expiry_and_upsert(self):
        entry = {"cache_key": "ck", "query": "community radio",
                 "params": {"gl": "us"}, "results": [{"link": "a"}],
                 "fetched_at": "2026-12-01T00:00:00+00:00",
                 "expires_at": "2026-12-31T00:00:00+00:00"}
        self.storage.put_serpapi_cache(entry)
        got = self.storage.get_serpapi_cache("ck", "2026-12-21T00:00:00+00:00")
        self.assertEqual(got["results"], [{"link": "a"}])
        self.assertEqual(got["params"], {"gl": "us"})
        self.assertIsNone(self.storage.get_serpapi_cache(
            "ck", "2027-01-01T00:00:00+00:00"))
        self.storage.put_serpapi_cache(dict(entry, results=[{"link": "b"}],
                                            expires_at="2027-02-01T00:00:00+00:00"))
        got = self.storage.get_serpapi_cache("ck", "2027-01-01T00:00:00+00:00")
        self.assertEqual(got["results"], [{"link": "b"}])
        self.assertEqual(self.admin.execute(
            "SELECT count(*) AS n FROM serpapi_query_cache").fetchone()["n"], 1)


# ---------------------------------------------------------------------------
# 3. Spend lock on a real PostgreSQL server (single process, several sessions)
# ---------------------------------------------------------------------------

class SpendLockLive(_LiveDb):

    def setUp(self):
        super().setUp()
        self.storage = self.open_storage()

    def test_successful_reservation_holds_the_advisory_lock(self):
        pid = self.storage._conn.info.backend_pid
        with spend.ledger_guard(self.storage):
            self.assertEqual(self.advisory_holders(), [pid])
            budget = spend.reserve_budget(self.storage, category="radio")
            self.storage.record_discovery_job(_queued("job_" + "1" * 24, budget))
        self.assertEqual(budget, 8)
        self.assertEqual(self.advisory_holders(), [])
        [row] = self.jobs()
        self.assertEqual((row["status"], row["queries_run"]), ("queued", 8))

    def test_account_snapshot_is_fetched_before_the_database_lock(self):
        observed = []
        fetcher = _AccountFetcher(
            _account_body(left=2),
            on_fetch=lambda: observed.append(
                (spend.LEDGER_LOCK.locked(), self.advisory_holders())))
        sb.set_account_fetcher(fetcher)
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}):
            with spend.ledger_guard(self.storage):
                inside = self.advisory_holders()
                budget = spend.reserve_budget(self.storage, category="radio")
                self.storage.record_discovery_job(
                    _queued("job_" + "2" * 24, budget))
        self.assertEqual(observed, [(False, [])])   # no lock of any kind held
        self.assertEqual(fetcher.calls, 1)          # nothing fetched inside
        self.assertEqual(inside, [self.storage._conn.info.backend_pid])
        self.assertEqual(budget, 2)                 # SerpAPI reports 2 left

    def test_account_api_outage_fails_closed_with_nothing_written(self):
        sb.set_account_fetcher(_AccountFetcher(ok=False))
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}):
            with self.assertRaises(spend.AllowanceUnknown):
                with spend.ledger_guard(self.storage):
                    spend.reserve_budget(self.storage, category="radio")
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.advisory_holders(), [])

    def test_lock_timeout_while_another_session_holds_it(self):
        import psycopg
        from database.pg_store import PostgresStorage
        holder = psycopg.connect(self.dsn, autocommit=True)
        self.addCleanup(holder.close)
        holder.execute("SELECT pg_advisory_lock(%s)",
                       (PostgresStorage._SPEND_LOCK_KEY,))
        self.assertEqual(self.advisory_holders(), [holder.info.backend_pid])

        finished = {}

        def other_request():   # same storage, same connection, mid-wait
            time.sleep(0.2)
            self.storage.list_discovery_jobs(limit=5)
            finished["at"] = time.monotonic()

        worker = threading.Thread(target=other_request)
        started = time.monotonic()
        worker.start()
        with self.assertRaises(spend.SpendLockTimeout) as ctx:
            with spend.ledger_guard(self.storage, timeout=1.5):
                self.fail("must not enter while another session holds it")
        elapsed = time.monotonic() - started
        worker.join(5)
        self.assertIsInstance(ctx.exception, spend.SpendCapExceeded)
        self.assertGreaterEqual(elapsed, 1.5)
        self.assertLess(elapsed, 4.0)
        self.assertLess(finished["at"] - started, 1.5,
                        "other requests must not wait for the spend lock")
        self.assertFalse(spend.LEDGER_LOCK.locked())
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.advisory_holders(), [holder.info.backend_pid])

        # Env-configured timeout, default call path.
        with mock.patch.dict(os.environ,
                             {"MIE_SPEND_LOCK_TIMEOUT_SECONDS": "0.3"}):
            started = time.monotonic()
            with self.assertRaises(spend.SpendLockTimeout):
                with spend.ledger_guard(self.storage):
                    self.fail("must not enter")
            self.assertLess(time.monotonic() - started, 2.0)

        # Once released, the next reservation goes through.
        holder.execute("SELECT pg_advisory_unlock(%s)",
                       (PostgresStorage._SPEND_LOCK_KEY,))
        with spend.ledger_guard(self.storage, timeout=1.5):
            budget = spend.reserve_budget(self.storage, category="radio")
            self.storage.record_discovery_job(_queued("job_" + "3" * 24, budget))
        self.assertEqual(budget, 8)

    def test_terminated_lock_connection_writes_nothing(self):
        pid = self.storage._conn.info.backend_pid
        with self.assertRaises(spend.SpendLockLost):
            with spend.ledger_guard(self.storage, timeout=2):
                self.assertEqual(self.advisory_holders(), [pid])
                self.admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
                self._wait_gone(pid)
                # The server released the session lock with the session.
                self.assertEqual(self.advisory_holders(), [])
                budget = spend.reserve_budget(self.storage, category="radio")
                self.storage.record_discovery_job(
                    _queued("job_" + "4" * 24, budget))
        self.assertEqual(self.jobs(), [])              # no reservation written
        self.assertEqual(self.advisory_holders(), [])
        self.assertNotEqual(self.storage._conn.info.backend_pid, pid)
        self.assertFalse(spend.LEDGER_LOCK.locked())
        # The storage recovered: the next guarded reservation works.
        with spend.ledger_guard(self.storage, timeout=2):
            budget = spend.reserve_budget(self.storage, category="radio")
            self.storage.record_discovery_job(_queued("job_" + "5" * 24, budget))
        self.assertEqual([r["queries_run"] for r in self.jobs()], [8])

    def test_replaced_connection_refuses_the_write(self):
        import psycopg
        from database.pg_store import PostgresStorage
        pid = self.storage._conn.info.backend_pid
        with self.assertRaises(spend.SpendLockLost):
            with spend.ledger_guard(self.storage, timeout=2):
                self.storage._recover_connection()   # pool/reconnect swap
                self._wait_gone(pid)
                # The lock is really gone: another session could take it now.
                other = psycopg.connect(self.dsn, autocommit=True)
                try:
                    got = other.execute(
                        "SELECT pg_try_advisory_lock(%s)",
                        (PostgresStorage._SPEND_LOCK_KEY,)).fetchone()[0]
                    self.assertTrue(got)
                    other.execute("SELECT pg_advisory_unlock(%s)",
                                  (PostgresStorage._SPEND_LOCK_KEY,))
                finally:
                    other.close()
                self.storage.record_discovery_job(_queued("job_" + "6" * 24, 8))
        self.assertEqual(self.jobs(), [])
        self.assertEqual(self.advisory_holders(), [])

    def test_unguarded_writes_are_unaffected_by_another_threads_lock(self):
        done = threading.Event()

        def writer():
            self.storage.record_discovery_job(_queued("job_" + "7" * 24, 1))
            done.set()

        with spend.ledger_guard(self.storage, timeout=2):
            thread = threading.Thread(target=writer)
            thread.start()
            self.assertTrue(done.wait(5))
            thread.join(5)
        self.assertEqual(len(self.jobs()), 1)

    def _wait_gone(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            alive = self.admin.execute(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE pid = %s",
                (pid,)).fetchone()["n"]
            if not alive:
                return
            time.sleep(0.05)
        self.fail(f"backend {pid} did not exit")


# ---------------------------------------------------------------------------
# 4. Independent OS processes racing for the same budget
# ---------------------------------------------------------------------------

class IndependentProcessConcurrency(_LiveDb):
    """Separate Python processes, each with its own storage, connection and
    in-process lock; only the PostgreSQL advisory lock serialises them."""

    last_race: dict = {}

    def setUp(self):
        super().setUp()
        self.storage = self.open_storage()   # migrations applied once here

    def race(self, *, processes, attempts, want, env=None, hold=0.05,
             gap=0.6):
        import tempfile
        barrier = tempfile.mkdtemp(prefix="mie_pg_barrier_")
        self.addCleanup(__import__("shutil").rmtree, barrier, True)
        child_env = dict(os.environ)
        procs = []
        for n in range(processes):
            args = {"dsn": self.dsn, "barrier_dir": barrier,
                    "attempts": attempts, "want": want, "hold": hold,
                    "gap": gap, "tag": f"p{n}", "category": "radio",
                    "timeout": 60,
                    "env": dict(BUDGET_ENV, **(env or {}))}
            procs.append(subprocess.Popen(
                [sys.executable, "-m", "tests._pg_spend_worker",
                 json.dumps(args)],
                cwd=str(ROOT), env=child_env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True))
        deadline = time.time() + 240
        while sum(1 for f in os.listdir(barrier)
                  if f.startswith("ready_")) < processes:
            self.assertLess(time.time(), deadline, "workers never got ready")
            for proc in procs:
                self.assertIsNone(proc.poll(), "a worker exited before the race")
            time.sleep(0.05)
        start_at = time.time()
        with open(os.path.join(barrier, "go"), "w") as fh:
            fh.write("go")
        outputs = []
        for proc in procs:
            out, err = proc.communicate(timeout=180)
            self.assertEqual(proc.returncode, 0, err[-2000:])
            outputs.append(json.loads(out.strip().splitlines()[-1]))
        pids = {o["pid"] for o in outputs}
        self.assertEqual(len(pids), processes, "workers must be separate processes")
        for o in outputs:
            self.assertLess(o["ready_at"], start_at,
                            "a worker started late; the race was not simultaneous")
        flat = [dict(r, pid=o["pid"]) for o in outputs for r in o["results"]]
        accepted = [r for r in flat if r["ok"]]
        refused = [r for r in flat if not r["ok"]]
        # Critical sections never overlapped across processes.
        spans = sorted((r["enter"], r["exit"]) for r in accepted)
        for (_, prev_exit), (enter, _) in zip(spans, spans[1:]):
            self.assertGreaterEqual(enter, prev_exit,
                                    "two processes were inside the guard at once")
        result = {"attempted": len(flat), "accepted": len(accepted),
                  "granted": sum(r["budget"] for r in accepted),
                  "refused": len(refused),
                  "refusal_kinds": sorted({r["error"] for r in refused}),
                  "accepted_by_pid": {p: sum(1 for r in accepted if r["pid"] == p)
                                      for p in sorted(pids)},
                  "ledger_reserved_today": self._reserved_today()}
        print(f"\n[{self._testMethodName}] {json.dumps(result)}")
        type(self).last_race[self._testMethodName] = result
        return result

    def _reserved_today(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.admin.execute(
            "SELECT COALESCE(SUM(queries_run), 0) AS n FROM discovery_jobs "
            "WHERE status = 'queued' AND left(started_at, 10) = %s",
            (today,)).fetchone()["n"]

    def test_daily_limit_of_8_across_processes(self):
        r = self.race(processes=4, attempts=4, want=1)
        self.assertEqual(r["attempted"], 16)
        self.assertEqual(r["granted"], 8)
        self.assertEqual(r["accepted"], 8)
        self.assertEqual(r["ledger_reserved_today"], 8)
        self.assertEqual(r["refusal_kinds"], ["SpendCapExceeded"])
        self.assertGreaterEqual(
            sum(1 for n in r["accepted_by_pid"].values() if n), 2,
            "contention: more than one process must have won reservations")

    def test_larger_requests_never_exceed_the_daily_limit(self):
        r = self.race(processes=3, attempts=2, want=3)
        self.assertEqual(r["granted"], 8)              # 3 + 3 + 2
        self.assertEqual(r["ledger_reserved_today"], 8)

    def test_rolling_window_of_56_across_processes(self):
        today = datetime.now(timezone.utc).date()
        for back, n in zip(range(1, 7), (9, 9, 9, 9, 9, 8)):   # 53 in 6 days
            self.seed(self.storage, today - timedelta(days=back), n)
        state = sb.compute_state(self.storage, use_account=False)
        self.assertEqual(state.limiting_factor, "weekly_window")
        r = self.race(processes=3, attempts=3, want=1)
        self.assertEqual(r["granted"], 3)              # 56 - 53
        self.assertEqual(r["ledger_reserved_today"], 3)
        self.assertEqual(sb.compute_state(self.storage, use_account=False)
                         .used_rolling_168h, 56)

    def test_final_weekly_searches_on_the_168_hour_boundary(self):
        """53 inside the true 168-hour window, 8 of them 167 hours old (a
        calendar date the old 'today + 6 days' rule ignored), plus 10 just
        outside. Only 3 may be granted across all processes."""
        now = datetime.now(timezone.utc)
        if now.hour == 23:
            self.skipTest("167 hours ago is still day -6 during hour 23 UTC; "
                          "the old/new discrimination needs another hour")
        for back in range(1, 6):                                  # 45 inside
            self.seed(self.storage, now - timedelta(days=back, hours=1), 9)
        self.seed(self.storage, now - timedelta(hours=167), 8)    # inside
        self.seed(self.storage,
                  now - timedelta(hours=168, minutes=10), 10)     # outside
        state = sb.compute_state(self.storage, use_account=False)
        self.assertEqual(state.used_rolling_168h, 53)
        self.assertEqual(state.limiting_factor, "weekly_window")
        self.assertEqual(state.available["radio"], 3)
        r = self.race(processes=4, attempts=3, want=1)
        self.assertEqual(r["attempted"], 12)
        self.assertEqual(r["accepted"], 3)
        self.assertEqual(r["granted"], 3)                         # 56 - 53
        self.assertEqual(r["ledger_reserved_today"], 3)
        self.assertEqual(r["refusal_kinds"], ["SpendCapExceeded"])
        after = sb.compute_state(self.storage, use_account=False)
        self.assertEqual(after.used_rolling_168h, 56)
        self.assertEqual(after.weekly_room_now, 0)
        # The 8 stamped 167h ago leave the window in about an hour.
        self.assertEqual(
            sb.parse_utc(after.weekly_frees_at),
            sb.parse_utc((now - timedelta(hours=167)).isoformat())
            + timedelta(hours=168))

    def test_billing_cycle_ceiling_of_250_across_processes(self):
        today = datetime.now(timezone.utc).date()
        start = next(today - timedelta(days=k) for k in range(10, 21)
                     if (today - timedelta(days=k)).day <= 28)
        cycle = sb.billing_cycle(today, cycle_day=start.day)
        self.assertEqual(cycle.start, start)
        self.seed(self.storage, start, 248)            # outside the 7-day window
        env = {"MIE_SERPAPI_BILLING_CYCLE_DAY": str(start.day)}
        with mock.patch.dict(os.environ, env):
            state = sb.compute_state(self.storage, use_account=False)
        self.assertEqual(state.limiting_factor, "billing_cycle")
        self.assertEqual(state.used_cycle, 248)
        r = self.race(processes=3, attempts=2, want=1, env=env)
        self.assertEqual(r["granted"], 2)              # 250 - 248
        with mock.patch.dict(os.environ, env):
            after = sb.compute_state(self.storage, use_account=False)
        self.assertEqual(after.used_cycle, 250)


# ---------------------------------------------------------------------------
# 4b. Rolling 168-hour window: SQLite and PostgreSQL agree exactly
# ---------------------------------------------------------------------------

class RollingWindowParityLive(_LiveDb):
    """The same ledger in SQLite and PostgreSQL gives identical budget states
    and identical reservation outcomes at boundary instants (fixed clock)."""

    env = {"MIE_SERPAPI_BILLING_CYCLE_DAY": "16"}
    T0 = datetime(2026, 12, 21, 0, 30, tzinfo=timezone.utc)

    def setUp(self):
        super().setUp()
        from database.service import PersistenceService
        self.pg = self.open_storage()
        self.lite = PersistenceService(":memory:")
        self.addCleanup(self.lite.close)
        H = timedelta(hours=1)
        rows = [  # (started, completed or None, n)
            (datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc), "same", 8),
            (datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc), "same", 7),  # == t0-168h
            (datetime(2026, 12, 14, 0, 30, 1, tzinfo=timezone.utc), "same", 1),
            (datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc),
             datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc), 2),         # finished inside
            (datetime(2026, 12, 20, 23, 59, 59, tzinfo=timezone.utc), None, 3),  # in flight
            (datetime(2026, 12, 21, 0, 0, 0, tzinfo=timezone.utc), "same", 2),
        ]
        for d in range(15, 20):
            rows.append((datetime(2026, 12, d, 12, tzinfo=timezone.utc), "same", 7))
        rows.append((datetime(2026, 12, 18, 12, tzinfo=timezone.utc) + H,
                     "same", 0))
        for i, (started, completed, n) in enumerate(rows):
            if completed == "same":
                completed = started
            report = {
                "run_id": f"job_par{i:021x}", "organization_type":
                    ("radio", "dj", "music_blog")[i % 3],
                "config": {}, "provider": spend.SPEND_PROVIDER,
                "status": "completed" if completed else "running",
                "queries_run": n, "candidates_found": 0,
                "records_ingested": 0, "duplicates": 0, "failures": 0,
                "error": None, "started_at": started.isoformat(),
                "completed_at": completed.isoformat() if completed else None}
            self.pg.record_discovery_job(report)
            self.lite.record_discovery_job(report)

    INSTANTS = (
        T0,
        datetime(2026, 12, 21, 0, 30, 0, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 1, 0, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 23, 29, 59, tzinfo=timezone.utc),
        datetime(2026, 12, 21, 23, 30, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc),
    )

    def test_identical_state_at_every_boundary_instant(self):
        seen = set()
        for now in self.INSTANTS:
            with self.subTest(now=now):
                a = sb.compute_state(self.lite, now=now, use_account=False)
                b = sb.compute_state(self.pg, now=now, use_account=False)
                self.assertEqual(a.to_dict(), b.to_dict())
                expected = sum(n for ts, n in self._stamps()
                               if ts > now - timedelta(hours=168))
                self.assertEqual(b.used_rolling_168h, expected)
                self.assertEqual(
                    sb.display_summary(self.lite, now=now)["weekly"],
                    sb.display_summary(self.pg, now=now)["weekly"])
                seen.add(b.used_rolling_168h)
        self.assertGreater(len(seen), 2, "the instants must cross boundaries")

    def _stamps(self):
        return [(sb.parse_utc(r["completed_at"] or r["started_at"]),
                 r["queries_run"])
                for r in self.lite.list_discovery_jobs(limit=100)]

    def test_identical_reservation_outcomes(self):
        for now in self.INSTANTS:
            outcomes = []
            for repo in (self.lite, self.pg):
                try:
                    with spend.ledger_guard(repo):
                        outcomes.append(spend.reserve_budget(
                            repo, now=now, category="radio", want=8))
                except spend.SpendCapExceeded as exc:
                    outcomes.append(type(exc).__name__)
            with self.subTest(now=now):
                self.assertEqual(outcomes[0], outcomes[1])
                state = sb.compute_state(self.pg, now=now, use_account=False)
                if isinstance(outcomes[1], int):
                    self.assertLessEqual(
                        state.used_rolling_168h + outcomes[1], 56)


# ---------------------------------------------------------------------------
# 5. Failed-run accounting through the PostgreSQL job/storage path
# ---------------------------------------------------------------------------

class FailedRunAccountingLive(_LiveDb):

    def setUp(self):
        super().setUp()
        self.storage = self.open_storage()

    def _run(self, org, query, web, limit=25):
        from discovery.jobs import run_discovery_job
        return run_discovery_job(self.storage, {
            "organization_type": org, "query": query, "limit": limit},
            fetcher=web)

    def test_radio_failure_after_searching_keeps_the_reservation(self):
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.radio.jobs.ingest_station_discovery",
                        side_effect=RuntimeError("database write failed")):
            with self.assertRaises(RuntimeError) as ctx:
                self._run("radio", "community radio", web)
        searched = _serp_calls(web)
        self.assertGreater(searched, 0)
        self.assertEqual(ctx.exception.requests_used, searched)
        [row] = self.jobs()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["queries_run"], 8)
        self.assertGreaterEqual(row["queries_run"], searched)
        self.assertEqual(sb.compute_state(self.storage, use_account=False)
                         .used_rolling_168h, 8)

    def test_radio_failure_during_enrichment(self):
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.radio.jobs._build_enrichment",
                        side_effect=RuntimeError("enrichment crashed")):
            with self.assertRaises(RuntimeError):
                self._run("radio", "community radio", web)
        [row] = self.jobs()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["queries_run"], 8)
        self.assertGreaterEqual(row["queries_run"], _serp_calls(web))

    def test_dj_failure_after_searching_keeps_the_reservation(self):
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.djs.jobs.ingest_dj_discovery",
                        side_effect=RuntimeError("database write failed")):
            with self.assertRaises(RuntimeError) as ctx:
                self._run("dj", "house dj", web, limit=10)
        searched = _serp_calls(web)
        self.assertGreater(searched, 0)
        self.assertEqual(ctx.exception.requests_used, searched)
        [row] = self.jobs()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["queries_run"], 8)

    def _background(self, org, query, web, patch_target):
        from discovery.async_discovery import DiscoveryJobScheduler
        from discovery.jobs import prepare_discovery_job
        org_type, config = prepare_discovery_job(
            {"organization_type": org, "query": query, "limit": 10})
        run_id = "job_" + uuid.uuid4().hex[:24]
        scheduler = DiscoveryJobScheduler(self.storage, fetcher=web)
        with mock.patch(patch_target, side_effect=RuntimeError("db down")):
            scheduler.submit(run_id, org_type, config,
                             datetime.now(timezone.utc).isoformat())
            queued = self.storage.get_discovery_job(run_id)
            deadline = time.monotonic() + 60
            row = queued
            while time.monotonic() < deadline:
                row = self.storage.get_discovery_job(run_id)
                if row["status"] not in ("queued", "running"):
                    break
                time.sleep(0.1)
        return queued, row

    def test_background_radio_job_failure_keeps_the_reservation(self):
        web = _Web(pages=_station_pages())
        queued, row = self._background(
            "radio", "community radio", web,
            "discovery.radio.jobs.ingest_station_discovery")
        self.assertEqual((queued["status"], queued["queries_run"]), ("queued", 8))
        self.assertEqual(row["status"], "failed")
        self.assertGreater(_serp_calls(web), 0)
        self.assertEqual(row["queries_run"], 8)
        self.assertEqual(len(self.jobs()), 1)   # worker wrote the same row

    def test_background_dj_job_failure_keeps_the_reservation(self):
        web = _Web(pages=_station_pages())
        queued, row = self._background(
            "dj", "house dj", web, "discovery.djs.jobs.ingest_dj_discovery")
        self.assertEqual(row["status"], "failed")
        self.assertGreater(_serp_calls(web), 0)
        self.assertEqual(row["queries_run"], queued["queries_run"])
        self.assertEqual(row["queries_run"], 8)

    def _instant_dj(self, provider, **patches):
        from backend.routes import dispatch
        targets = [mock.patch("discovery.djs.selector."
                              "select_djs_discovery_provider",
                              return_value=provider)]
        targets += [mock.patch(t, **kw) for t, kw in patches.items()]
        for t in targets:
            t.start()
        try:
            try:
                return dispatch(self.storage, "POST", "/api/v1/djs/discover",
                                {}, json.dumps({"query": "house dj",
                                                "limit": 5}).encode(),
                                headers=AUTO)
            except Exception as exc:   # the route re-raises after recording
                return exc
        finally:
            for t in reversed(targets):
                t.stop()

    def _dj_provider(self):
        from discovery.djs.serpapi_provider import SerpApiSearchDjsProvider
        from tests.test_discovery_spend import _Fetcher
        fetcher = _Fetcher(status=200)
        return SerpApiSearchDjsProvider(
            base_url="https://serpapi.example/search", api_key=SERPAPI_KEY,
            fetcher=fetcher), fetcher

    def test_instant_dj_search_failing_after_searching(self):
        from discovery.djs.pipeline import DjsDiscoveryEngine
        provider, fetcher = self._dj_provider()
        real_run = DjsDiscoveryEngine.run

        def run_then_crash(engine, request):
            real_run(engine, request)          # real searches are issued
            raise RuntimeError("engine crashed after searching")

        result = self._instant_dj(provider, **{
            "discovery.djs.pipeline.DjsDiscoveryEngine.run":
                {"new": run_then_crash}})
        if not isinstance(result, Exception):      # dispatcher answered 5xx
            self.assertGreaterEqual(result[0], 500)
        self.assertGreater(len(fetcher.calls), 0)
        [row] = self.jobs()
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["provider"], spend.SPEND_PROVIDER)
        self.assertEqual(row["queries_run"], 8)          # reservation kept
        self.assertGreaterEqual(row["queries_run"], provider.requests_issued)

    def test_instant_dj_search_failing_during_ingest(self):
        provider, fetcher = self._dj_provider()
        self._instant_dj(provider, **{
            "djs.service.ingest_dj_discovery":
                {"side_effect": RuntimeError("database write failed")}})
        self.assertGreater(len(fetcher.calls), 0)
        [row] = self.jobs()
        # No terminal row is written; the full reservation stays counted.
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["queries_run"], 8)
        self.assertEqual(sb.compute_state(self.storage, use_account=False)
                         .used_rolling_168h, 8)

    def test_instant_dj_search_success_records_actual_requests(self):
        provider, _ = self._dj_provider()
        status, _body = self._instant_dj(provider)
        self.assertEqual(status, 200)
        [row] = self.jobs()
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["queries_run"], provider.requests_issued)

    def test_industry_preflight_failure_is_still_zero_cost(self):
        from discovery.jobs import execute_discovery_job

        def fail_before_provider(*args, **kwargs):
            raise RuntimeError("validation failed before provider")

        with mock.patch.dict("discovery.jobs._RUNNERS",
                             {"music_blog": fail_before_provider}, clear=True):
            with self.assertRaises(RuntimeError):
                execute_discovery_job(
                    self.storage, "job_" + "e" * 24, "music_blog",
                    {"query": "music", "limit": 1},
                    record_running=True, reserved_requests=1)
        row = self.storage.get_discovery_job("job_" + "e" * 24)
        self.assertEqual((row["status"], row["queries_run"]), ("failed", 0))


if __name__ == "__main__":
    unittest.main()
