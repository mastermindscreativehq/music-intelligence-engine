"""Spend-ledger safety: failed-run accounting, Account API outside the lock,
lock timeouts / lost locks, fallback budgets and budget display accuracy.

No network and no real database server: SerpAPI is an in-memory fake web, the
Account API is a fake fetcher, and the PostgreSQL advisory lock is exercised
against a fake connection that emulates ``pg_try_advisory_lock``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from crawler.http import FetchResult
from database.service import PersistenceService
from discovery import serpapi_budget as sb
from discovery import spend
from discovery.jobs import _base_report, failed_run_requests, run_discovery_job
from tests._db_safety import OfflineAccountFetcher
from tests.test_station_research import (
    SERPAPI_API_KEY_ENV,
    SERPAPI_KEY,
    _Web,
    _station_pages,
)

ROOT = Path(__file__).resolve().parents[1]


def _serp_calls(web) -> int:
    return sum(1 for u in web.calls if "engine=google" in u)


def _account_body(left=250, plan=250, renewal="2027-01-16"):
    return json.dumps({"api_key": SERPAPI_KEY, "account_email": "x@example.org",
                       "plan_name": "Free Plan", "searches_per_month": plan,
                       "plan_searches_left": left, "total_searches_left": left,
                       "this_month_usage": plan - left,
                       "plan_renewal_date": renewal})


class _AccountFetcher:
    def __init__(self, body=None, ok=True, on_fetch=None):
        self.body, self.ok, self.on_fetch = body, ok, on_fetch
        self.calls = 0

    def fetch(self, url, timeout=None):
        self.calls += 1
        if self.on_fetch:
            self.on_fetch()
        if not self.ok:
            return FetchResult(url=url, status=503, error_kind="http_status",
                               error_message="HTTP 503")
        return FetchResult(url=url, status=200, content_type="application/json",
                           body=self.body, final_url=url)


class _Base(unittest.TestCase):
    env: dict = {}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "s.db"))
        base = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
                "MIE_SERPAPI_BILLING_CYCLE_DAY": "",
                "MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
                "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "",
                "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "",
                "MIE_SERPAPI_RESERVE": "0",
                SERPAPI_API_KEY_ENV: SERPAPI_KEY}
        base.update(self.env)
        self._env = mock.patch.dict(os.environ, base)
        self._env.start()
        sb.set_account_fetcher(OfflineAccountFetcher())
        self._n = 0

    def tearDown(self):
        self._env.stop()
        sb.set_account_fetcher(OfflineAccountFetcher())
        self.repo.close()
        self._tmp.cleanup()

    def seed(self, day, n, org="dj"):
        self._n += 1
        started = (f"{day.isoformat()}T10:00:00+00:00"
                   if not isinstance(day, datetime) else day.isoformat())
        self.repo.record_discovery_job({
            "run_id": f"job_{self._n:024x}", "organization_type": org,
            "config": {}, "provider": spend.SPEND_PROVIDER,
            "status": "completed", "queries_run": n, "candidates_found": 0,
            "records_ingested": 0, "duplicates": 0, "failures": 0,
            "error": None, "started_at": started, "completed_at": started})

    def ledger_total(self) -> int:
        return sum(int(r["queries_run"])
                   for r in self.repo.list_discovery_jobs(limit=100))


# -- 1. failed-run accounting --------------------------------------------------

class FailedRunAccounting(_Base):
    def test_helper_never_releases_the_reservation(self):
        exc = RuntimeError("boom")
        self.assertEqual(failed_run_requests(exc, 8), 8)
        exc.requests_used = 3
        self.assertEqual(failed_run_requests(exc, 8), 8)
        self.assertEqual(failed_run_requests(exc, 0), 3)
        exc.requests_used = "junk"
        self.assertEqual(failed_run_requests(exc, 2), 2)
        self.assertEqual(failed_run_requests(exc, 2, "radio"), 2)
        self.assertEqual(failed_run_requests(exc, 2, "dj"), 2)

    def test_industry_keeps_its_exact_attribution(self):
        exc = RuntimeError("pre-flight")
        self.assertEqual(failed_run_requests(exc, 6, "music_blog"), 0)
        exc.requests_used = 2
        self.assertEqual(failed_run_requests(exc, 6, "label_ar"), 2)

    def test_failed_radio_job_after_searching_keeps_every_attempt(self):
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.radio.jobs.ingest_station_discovery",
                        side_effect=RuntimeError("database write failed")):
            with self.assertRaises(RuntimeError) as ctx:
                run_discovery_job(self.repo, {"organization_type": "radio",
                                              "query": "community radio",
                                              "limit": 25}, fetcher=web)
        searched = _serp_calls(web)
        self.assertGreater(searched, 0)
        self.assertEqual(ctx.exception.requests_used, searched)
        [row] = self.repo.list_discovery_jobs(limit=5)
        self.assertEqual(row["status"], "failed")
        self.assertGreaterEqual(row["queries_run"], searched)
        # The reservation (8 today) is kept, not released.
        self.assertEqual(row["queries_run"], 8)
        self.assertEqual(sb.compute_state(self.repo).used_rolling_168h, 8)

    def test_failed_radio_job_during_enrichment(self):
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.radio.jobs._build_enrichment",
                        side_effect=RuntimeError("enrichment crashed")):
            with self.assertRaises(RuntimeError):
                run_discovery_job(self.repo, {"organization_type": "radio",
                                              "query": "community radio",
                                              "limit": 25}, fetcher=web)
        self.assertGreaterEqual(self.ledger_total(), _serp_calls(web))
        self.assertGreater(_serp_calls(web), 0)

    def test_failed_dj_job_after_searching_keeps_every_attempt(self):
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.djs.jobs.ingest_dj_discovery",
                        side_effect=RuntimeError("database write failed")):
            with self.assertRaises(RuntimeError) as ctx:
                run_discovery_job(self.repo, {"organization_type": "dj",
                                              "query": "house dj",
                                              "limit": 10}, fetcher=web)
        searched = _serp_calls(web)
        self.assertGreater(searched, 0)
        self.assertEqual(ctx.exception.requests_used, searched)
        [row] = self.repo.list_discovery_jobs(limit=5)
        self.assertEqual(row["status"], "failed")
        self.assertGreaterEqual(row["queries_run"], searched)

    def test_background_worker_failure_keeps_reservation(self):
        from discovery.jobs import execute_discovery_job
        web = _Web(pages=_station_pages())
        with mock.patch("discovery.radio.jobs.ingest_station_discovery",
                        side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                execute_discovery_job(
                    self.repo, "job_" + "a" * 24, "radio",
                    {"query": "community radio", "limit": 25}, fetcher=web,
                    record_running=True, reserved_requests=5)
        row = self.repo.get_discovery_job("job_" + "a" * 24)
        self.assertEqual(row["status"], "failed")
        self.assertGreaterEqual(row["queries_run"], max(5, _serp_calls(web)))

    def test_failed_sync_dj_call_keeps_reservation(self):
        from discovery.djs.jobs import SyncDiscoverRun, finish_sync_discover
        provider = mock.Mock(spec=["requests_issued"])
        provider.requests_issued = 2
        run = SyncDiscoverRun(run_id="job_" + "b" * 24,
                              started_at=datetime.now(timezone.utc).isoformat(),
                              budget=6, config={})
        finish_sync_discover(self.repo, run, provider, status="failed",
                             error="boom")
        self.assertEqual(self.repo.get_discovery_job(run.run_id)["queries_run"], 6)
        # A completed call still records exactly what was issued.
        run2 = SyncDiscoverRun(run_id="job_" + "c" * 24,
                               started_at=run.started_at, budget=6, config={})
        finish_sync_discover(self.repo, run2, provider, status="completed")
        self.assertEqual(self.repo.get_discovery_job(run2.run_id)["queries_run"], 2)

    def test_not_configured_run_still_releases(self):
        with mock.patch.dict(os.environ, {SERPAPI_API_KEY_ENV: ""}):
            from discovery.djs.http_provider import DiscoveryProviderNotConfigured
            with self.assertRaises(DiscoveryProviderNotConfigured):
                run_discovery_job(self.repo, {"organization_type": "radio",
                                              "query": "community radio"},
                                  fetcher=_Web())
        self.assertEqual(self.ledger_total(), 0)


# -- 2. Account API outside the lock; outage; fallback ---------------------------

class AccountApiAndLock(_Base):
    env = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}

    def test_account_api_is_called_outside_the_ledger_lock(self):
        seen = []
        fetcher = _AccountFetcher(_account_body(),
                                  on_fetch=lambda: seen.append(spend.LEDGER_LOCK.locked()))
        sb.set_account_fetcher(fetcher)
        with spend.ledger_guard(self.repo):
            budget = spend.reserve_budget(self.repo, category="radio")
        self.assertEqual(seen, [False])
        self.assertEqual(budget, 8)

    def test_no_account_call_inside_the_guard_even_when_cache_is_cold(self):
        fetcher = _AccountFetcher(ok=False)          # outage: nothing cached
        sb.set_account_fetcher(fetcher)
        with self.assertRaises(spend.AllowanceUnknown):
            with spend.ledger_guard(self.repo):
                spend.reserve_budget(self.repo, category="radio")
        self.assertEqual(fetcher.calls, 1)           # only the prefetch

    def test_account_api_outage_fails_closed_without_fallback(self):
        sb.set_account_fetcher(_AccountFetcher(ok=False))
        with self.assertRaises(spend.AllowanceUnknown):
            run_discovery_job(self.repo, {"organization_type": "radio",
                                          "query": "community radio"},
                              fetcher=_Web())
        self.assertEqual(self.ledger_total(), 0)

    def test_configured_fallback_budget_during_outage(self):
        sb.set_account_fetcher(_AccountFetcher(ok=False))
        with mock.patch.dict(os.environ, {
                "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
                "MIE_SERPAPI_BILLING_CYCLE_DAY": "16",
                "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "100000",
                "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "100"}):
            today = datetime.now(timezone.utc)
            cycle = sb.billing_cycle(today.date(), cycle_day=16)
            self.seed(cycle.start, 248)
            with spend.ledger_guard(self.repo):
                granted = spend.reserve_budget(self.repo, category="radio")
            self.assertEqual(granted, 2)              # never past 250
            state = sb.compute_state(self.repo, use_account=False)
            self.assertEqual(state.cycle_source, "env_cycle_day")
            self.assertEqual(state.cycle_allowance, 250)

    def test_fallback_never_raises_the_plan_ceiling(self):
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "1000"}):
            state = sb.compute_state(
                self.repo, account=sb.parse_account_payload(_account_body()),
                use_account=False)
        self.assertEqual(state.cycle_allowance, 250)


# -- 3. lock timeouts and concurrency ----------------------------------------------

class LockTimeouts(_Base):
    def test_busy_process_lock_times_out_safely(self):
        spend.LEDGER_LOCK.acquire()
        try:
            started = time.monotonic()
            with self.assertRaises(spend.SpendLockTimeout) as ctx:
                with spend.ledger_guard(self.repo, timeout=0.2):
                    self.fail("must not enter")
            self.assertLess(time.monotonic() - started, 5)
            self.assertIsInstance(ctx.exception, spend.SpendCapExceeded)
        finally:
            spend.LEDGER_LOCK.release()
        self.assertEqual(self.ledger_total(), 0)

    def test_timeout_env_setting(self):
        with mock.patch.dict(os.environ, {"MIE_SPEND_LOCK_TIMEOUT_SECONDS": "3"}):
            self.assertEqual(spend.lock_timeout_seconds(), 3.0)
        with mock.patch.dict(os.environ, {"MIE_SPEND_LOCK_TIMEOUT_SECONDS": "0"}):
            self.assertEqual(spend.lock_timeout_seconds(), 0.1)

    def test_lock_released_after_refusal(self):
        self.seed(datetime.now(timezone.utc), 8)
        with self.assertRaises(spend.SpendCapExceeded):
            with spend.ledger_guard(self.repo):
                spend.reserve_budget(self.repo, category="radio")
        self.assertFalse(spend.LEDGER_LOCK.locked())


class _SharedAdvisory:
    """One cross-process lock shared by several simulated processes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.holds = 0
        self.max_holds = 0


class _Process:
    """A simulated server process: its own storage handle over the shared
    ledger and the shared advisory lock (bounded wait, like Postgres)."""

    def __init__(self, ledger, advisory):
        self.ledger, self.advisory = ledger, advisory

    def list_discovery_jobs(self, limit=200):
        return self.ledger.list_discovery_jobs(limit=limit)

    def record_discovery_job(self, report):
        return self.ledger.record_discovery_job(report)

    from contextlib import contextmanager

    @contextmanager
    def spend_ledger_lock(self, timeout_seconds=10.0):
        if not self.advisory.lock.acquire(timeout=timeout_seconds):
            raise spend.SpendLockTimeout("busy")
        self.advisory.holds += 1
        self.advisory.max_holds = max(self.advisory.max_holds,
                                      self.advisory.holds)
        try:
            yield
        finally:
            self.advisory.holds -= 1
            self.advisory.lock.release()


class _NoProcessLock:
    """Stands in for LEDGER_LOCK so threads behave like separate processes:
    only the shared advisory lock serialises them."""

    def acquire(self, timeout=-1):
        return True

    def release(self):
        pass

    def locked(self):
        return False


class CrossProcessConcurrency(_Base):
    def _race(self, workers, want=2, pre_seed=0):
        advisory = _SharedAdvisory()
        procs = [_Process(self.repo, advisory) for _ in range(3)]
        if pre_seed:
            self.seed(datetime.now(timezone.utc) - timedelta(days=1), pre_seed)
        granted, refused = [], []
        out_lock = threading.Lock()
        barrier = threading.Barrier(workers)
        now = datetime.now(timezone.utc).isoformat()

        def worker(i):
            proc = procs[i % len(procs)]
            barrier.wait()
            try:
                with spend.ledger_guard(proc):
                    n = spend.reserve_budget(proc, category="radio", want=want)
                    time.sleep(0.005)   # widen the race window
                    proc.record_discovery_job(_base_report(
                        f"job_{1000 + i:024x}", "radio", {}, now,
                        status="queued", queries_run=n))
                with out_lock:
                    granted.append(n)
            except spend.SpendCapExceeded as exc:
                with out_lock:
                    refused.append(str(exc))

        with mock.patch.object(spend, "LEDGER_LOCK", _NoProcessLock()):
            threads = [threading.Thread(target=worker, args=(i,))
                       for i in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(advisory.max_holds, 1)
        return granted, refused

    def test_daily_limit_holds_across_processes(self):
        granted, refused = self._race(12)
        self.assertEqual(sum(granted), 8)
        self.assertEqual(len(refused), 8)

    def test_weekly_limit_holds_across_processes(self):
        granted, _ = self._race(8, want=8, pre_seed=53)
        self.assertEqual(sum(granted), 3)
        self.assertEqual(sb.compute_state(self.repo).used_rolling_168h, 56)


# -- PostgreSQL advisory lock against a fake connection -------------------------

class _FakeServer:
    def __init__(self):
        self.mutex = threading.Lock()
        self.owner = None


class _FakeCursor:
    def __init__(self, conn):
        self.conn, self._row = conn, None

    def execute(self, sql, params=None):
        self.conn.statements.append(sql)
        if self.conn.broken:
            raise ConnectionError("server closed the connection")
        server = self.conn.server
        if "pg_try_advisory_lock" in sql:
            with server.mutex:
                got = server.owner in (None, self.conn)
                if got:
                    server.owner = self.conn
            self._row = {"got": got}
        elif "pg_advisory_unlock" in sql:
            with server.mutex:
                if server.owner is self.conn:
                    server.owner = None
            self._row = {"pg_advisory_unlock": True}
        else:
            self._row = {"?column?": 1}

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, server):
        self.server, self.statements, self.broken = server, [], False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


def _pg(server):
    from database.pg_store import PostgresStorage
    store = object.__new__(PostgresStorage)
    store._lock = threading.RLock()
    store._owns_conn = False          # never reconnect on its own
    store._conn = _FakeConn(server)
    store._dsn = None
    return store


class PostgresAdvisoryLock(unittest.TestCase):
    def test_second_process_times_out_without_blocking_its_connection(self):
        server = _FakeServer()
        a, b = _pg(server), _pg(server)
        with a.spend_ledger_lock(timeout_seconds=5):
            probe = []

            def other_request():
                # Another request on process B keeps working while B polls.
                time.sleep(0.05)
                with b._lock:
                    probe.append("ran")

            t = threading.Thread(target=other_request)
            t.start()
            with self.assertRaises(spend.SpendLockTimeout):
                with b.spend_ledger_lock(timeout_seconds=0.3):
                    self.fail("must not enter")
            t.join()
            self.assertEqual(probe, ["ran"])
        # After A releases, B gets the lock.
        with b.spend_ledger_lock(timeout_seconds=1):
            self.assertIs(server.owner, b._conn)
        self.assertIsNone(server.owner)

    def test_broken_connection_fails_safe(self):
        server = _FakeServer()
        a = _pg(server)
        a._conn.broken = True
        with self.assertRaises(spend.SpendLockLost):
            with a.spend_ledger_lock(timeout_seconds=1):
                self.fail("must not enter")

    def test_replaced_connection_refuses_the_reservation_write(self):
        server = _FakeServer()
        a = _pg(server)
        with a.spend_ledger_lock(timeout_seconds=1):
            a._conn = _FakeConn(server)        # e.g. reconnect after a drop
            new_conn = a._conn
            with self.assertRaises(spend.SpendLockLost):
                a.record_discovery_job(_base_report(
                    "job_" + "d" * 24, "radio", {}, "2026-12-21T00:00:00+00:00",
                    status="queued", queries_run=3))
            self.assertFalse(any("INSERT" in s for s in new_conn.statements))
        # No unlock is sent on the new connection; other threads unaffected.
        self.assertFalse(any("unlock" in s for s in new_conn.statements))

    def test_other_threads_can_write_while_the_lock_is_held(self):
        server = _FakeServer()
        a = _pg(server)
        errors = []
        with a.spend_ledger_lock(timeout_seconds=1):
            a._conn = _FakeConn(server)

            def other():
                try:
                    a._check_spend_lock()
                except Exception as exc:   # pragma: no cover - failure path
                    errors.append(exc)

            t = threading.Thread(target=other)
            t.start()
            t.join()
        self.assertEqual(errors, [])


# -- 4. billing-cycle boundaries ---------------------------------------------------

class BillingCycleBoundaries(_Base):
    env = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "",
           "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "100",
           "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "100000"}

    def _state(self, now):
        snap = sb.parse_account_payload(_account_body(left=250))
        return sb.compute_state(self.repo, now=now, account=snap,
                                use_account=False)

    def test_last_second_before_renewal_counts_the_old_cycle(self):
        self.seed(date(2026, 12, 20), 250)
        before = self._state(datetime(2027, 1, 15, 23, 59, 59, tzinfo=timezone.utc))
        self.assertEqual(before.cycle_start, "2026-12-16")
        self.assertEqual(before.daily_total, 0)
        after = self._state(datetime(2027, 1, 16, 0, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(after.cycle_start, "2027-01-16")
        self.assertEqual(after.used_cycle, 0)
        self.assertEqual(after.daily_total, 100)

    def test_non_utc_clock_uses_the_utc_day(self):
        self.seed(date(2026, 12, 20), 250)
        # 2027-01-16 03:00 at +05:00 is still 2027-01-15 in UTC.
        local = datetime(2027, 1, 16, 3, 0, tzinfo=timezone(timedelta(hours=5)))
        self.assertEqual(self._state(local).cycle_start, "2026-12-16")

    def test_stale_snapshot_after_renewal_rolls_forward(self):
        state = self._state(datetime(2027, 1, 20, 9, tzinfo=timezone.utc))
        self.assertEqual((state.cycle_start, state.cycle_end),
                         ("2027-01-16", "2027-02-16"))


# -- 5. budget display accuracy -----------------------------------------------------

class BudgetDisplay(_Base):
    def summary(self, **kw):
        return sb.display_summary(self.repo, **kw)

    def test_fresh_day(self):
        s = self.summary()
        self.assertEqual(s["remaining_today"], 8)
        self.assertIsNone(s["blocked_by"])
        self.assertEqual(s["daily"], {"used": 0, "limit": 8, "remaining": 8})
        self.assertEqual(s["weekly"]["remaining"], 56)
        self.assertEqual(s["cycle"]["limit"], 250)

    def test_daily_limit_blocks(self):
        self.seed(datetime.now(timezone.utc), 8)
        s = self.summary()
        self.assertEqual(s["remaining_today"], 0)
        self.assertEqual(s["blocked_by"], "daily_limit")
        self.assertIn("00:00 UTC", s["blocked_message"])

    def test_weekly_window_blocks_even_with_daily_room(self):
        self.seed(datetime.now(timezone.utc).date() - timedelta(days=2), 56)
        s = self.summary()
        self.assertEqual(s["daily"]["remaining"], 8)      # daily alone says 8
        self.assertEqual(s["remaining_today"], 0)         # but nothing can run
        self.assertEqual(s["blocked_by"], "weekly_window")
        self.assertEqual(s["weekly"]["remaining"], 0)

    def test_billing_cycle_blocks(self):
        with mock.patch.dict(os.environ, {
                "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "100000"}):
            self.seed(datetime.now(timezone.utc).date() - timedelta(days=1), 250)
            s = self.summary()
        self.assertEqual(s["remaining_today"], 0)
        self.assertEqual(s["blocked_by"], "billing_cycle")
        self.assertEqual(s["cycle"]["remaining"], 0)

    def test_serpapi_remaining_blocks(self):
        snap = sb.parse_account_payload(_account_body(left=0))
        s = self.summary(account=snap)
        self.assertEqual(s["blocked_by"], "serpapi_remaining")
        self.assertEqual(s["serpapi"]["searches_left"], 0)
        self.assertEqual(s["serpapi"]["renewal_date"], "2027-01-16")

    def test_partial_day_shows_true_remaining(self):
        self.seed(datetime.now(timezone.utc).date() - timedelta(days=1), 52)
        s = self.summary()
        self.assertEqual(s["remaining_today"], 4)
        self.assertEqual(s["limiting_factor"], "weekly_window")
        self.assertIsNone(s["blocked_by"])

    def test_unknown_allowance_shows_zero_and_reason(self):
        with mock.patch.dict(os.environ, {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}):
            s = self.summary()
        self.assertFalse(s["allowance_known"])
        self.assertEqual(s["remaining_today"], 0)
        self.assertEqual(s["blocked_by"], "allowance_unknown")

    def test_category_share_note_before_release_hour(self):
        with mock.patch.dict(os.environ, {"MIE_SERPAPI_POOL_RELEASE_HOUR": "24"}):
            self.seed(datetime.now(timezone.utc), 3, "dj")
            s = self.summary()
        self.assertEqual(s["remaining_today"], 5)
        self.assertEqual(s["category_blocked"], ["dj"])

    def test_spend_summary_remaining_is_never_cap_minus_used(self):
        from backend.admin_ops import spend_summary
        self.seed(datetime.now(timezone.utc).date() - timedelta(days=2), 56)
        s = spend_summary(self.repo)
        self.assertEqual(s["daily_budget"], 8)
        self.assertEqual(s["used"], 0)
        self.assertEqual(s["remaining"], 0)         # not 8 - 0
        self.assertEqual(s["blocked_by"], "weekly_window")

    def test_panel_never_calls_serpapi(self):
        fetcher = _AccountFetcher(_account_body())
        sb.set_account_fetcher(fetcher)
        from backend.admin_ops import spend_summary
        spend_summary(self.repo)
        self.assertEqual(fetcher.calls, 0)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class BudgetPanelText(unittest.TestCase):
    """The browser formatter (frontend/js/views/budgetSummary.js) under Node."""

    def render(self, spend_summary: dict) -> dict:
        module = (ROOT / "frontend" / "js" / "views" / "budgetSummary.js").as_uri()
        script = (
            f"const m = await import({json.dumps(module)});"
            f"const s = {json.dumps(spend_summary)};"
            "console.log(JSON.stringify({headline: m.budgetHeadline(s),"
            " rows: m.budgetRows(s), gauge: m.budgetGauge(s)}));")
        proc = subprocess.run(["node", "--input-type=module", "-e", script],
                              capture_output=True, text=True,
                              encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def _real(self, seed=None, env=None):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        repo = PersistenceService(os.path.join(tmp.name, "p.db"))
        self.addCleanup(repo.close)
        e = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
             "MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
             "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "",
             "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": ""}
        e.update(env or {})
        with mock.patch.dict(os.environ, e):
            if seed:
                day, n = seed
                repo.record_discovery_job(_base_report(
                    "job_" + "e" * 24, "dj", {}, f"{day}T10:00:00+00:00",
                    status="completed", queries_run=n) | {
                        "provider": spend.SPEND_PROVIDER,
                        # A finished run carries its finish time (a row
                        # without one is an unsettled reservation).
                        "completed_at": f"{day}T10:00:00+00:00"})
            from backend.admin_ops import spend_summary
            return spend_summary(repo)

    def test_open_day_text(self):
        out = self.render(self._real())
        self.assertIn("8 searches can still start today", out["headline"])
        rows = dict(out["rows"])
        self.assertEqual(rows["Can still start today"], "8")
        self.assertNotIn("Rolling 7 days", rows)
        window = rows["Rolling 168 hours"]
        self.assertIn("0 of 56 used · 56 left since ", window)
        self.assertRegex(window, r"since \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC")
        self.assertIn("0 of 250 used", rows["Billing cycle"])
        self.assertEqual(out["gauge"]["max"], 8)

    def test_blocked_text_names_the_limit_and_shows_zero(self):
        two_days_ago = (datetime.now(timezone.utc).date()
                        - timedelta(days=2)).isoformat()
        out = self.render(self._real(seed=(two_days_ago, 56)))
        self.assertTrue(out["headline"].startswith("No searches can start"))
        self.assertIn("Rolling 168-hour limit of 56 reached", out["headline"])
        # The seeded run (10:00 two days ago) leaves the window 168h later.
        frees = (datetime.fromisoformat(f"{two_days_ago}T10:00:00+00:00")
                 + timedelta(hours=168)).strftime("%Y-%m-%d %H:%M UTC")
        self.assertIn(f"next search frees up at {frees}", out["headline"])
        self.assertNotIn("7-day", out["headline"])
        rows = dict(out["rows"])
        self.assertEqual(rows["Can still start today"], "0")
        self.assertEqual(rows["Limiting today"], "Rolling 168-hour limit")
        self.assertIn("56 of 56 used · 0 left", rows["Rolling 168 hours"])
        self.assertIn(f"next search frees at {frees}", rows["Rolling 168 hours"])

    def test_unknown_allowance_text(self):
        out = self.render(self._real(env={"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}))
        self.assertIn("allowance unknown", out["headline"].lower())
        self.assertEqual(dict(out["rows"])["Can still start today"], "0")


if __name__ == "__main__":
    unittest.main()
