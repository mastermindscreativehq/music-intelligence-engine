"""Discovery SerpAPI spend limits: 8 requests per run, 1 retry, 10 per UTC day.

Retries are requests, so they count toward the run budget and the daily total.
No test contacts SerpAPI or any other network host. The provider's fetcher is a
fake, and time.sleep is patched so retries do not wait.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

# Import the DJ job runner BEFORE any test patches
# ``discovery.djs.selector.select_djs_discovery_provider``: it binds that name
# at import time, so a first import inside a patch would keep the Mock for
# the rest of the process and silently break later DJ tests.
import discovery.djs.jobs  # noqa: F401
from backend.routes import dispatch
from crawler.http import FetchResult
from database.service import PersistenceService
from discovery.djs.serpapi_provider import SerpApiSearchDjsProvider
from discovery.models import DiscoveryRequest
from discovery.spend import (
    SEARCH_REQUESTS_PER_RUN,
    SEARCH_REQUESTS_PER_UTC_DAY,
    SPEND_PROVIDER,
    SpendCapExceeded,
    reserve_budget,
    utc_day,
)

TOKEN = "SPEND-TEST-AUTOMATION-TOKEN"
AUTO = {"Authorization": "Bearer " + TOKEN}
FAKE_KEY = "SPEND-TEST-KEY-NOT-REAL"
BASE = "https://serpapi.example/search"


class _Fetcher:
    """Fake HTTP fetcher. Records every call; never touches the network."""

    def __init__(self, status: int = 200, body: str | None = None):
        self.calls: list[str] = []
        self.status = status
        self.body = body if body is not None else json.dumps(
            {"organic_results": []})

    def fetch(self, url, timeout=None):
        self.calls.append(url)
        if self.status == 200:
            return FetchResult(url=url, status=200,
                               content_type="application/json",
                               body=self.body, final_url=url)
        return FetchResult(url=url, status=self.status,
                           error_kind="http_status",
                           error_message=f"HTTP {self.status}")


def _provider(fetcher) -> SerpApiSearchDjsProvider:
    return SerpApiSearchDjsProvider(base_url=BASE, api_key=FAKE_KEY,
                                    fetcher=fetcher)


def _queries(n: int) -> list[str]:
    return [f"independent dj query {i}" for i in range(n)]


def _job(run_id: str, started_at: str, queries_run: int,
         provider: str | None = SPEND_PROVIDER) -> dict:
    return {
        "run_id": run_id, "organization_type": "dj", "config": {},
        "provider": provider, "status": "completed",
        "queries_run": queries_run, "candidates_found": 0,
        "records_ingested": 0, "duplicates": 0, "failures": 0,
        "error": None, "started_at": started_at,
        "completed_at": started_at,
    }


def _run_id(i: int) -> str:
    return "job_" + f"{i:024x}"


def _now_iso(offset: timedelta = timedelta(0)) -> str:
    return (datetime.now(timezone.utc) + offset).isoformat(timespec="seconds")


class ProviderBudgetTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("discovery.djs.serpapi_provider.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_per_run_budget_counts_every_request(self):
        # Ten queries, every one answered 503: the run stops at the budget.
        fetcher = _Fetcher(status=503)
        provider = _provider(fetcher)
        provider.search(DiscoveryRequest(query="dj", limit=50), _queries(10))
        self.assertEqual(len(fetcher.calls), SEARCH_REQUESTS_PER_RUN)
        self.assertEqual(provider.requests_issued, SEARCH_REQUESTS_PER_RUN)
        kinds = [f.error_kind for f in provider.failures]
        self.assertIn("budget_exhausted", kinds)

    def test_one_retry_per_query(self):
        fetcher = _Fetcher(status=503)
        provider = _provider(fetcher)
        provider.search(DiscoveryRequest(query="dj", limit=50), _queries(1))
        self.assertEqual(len(fetcher.calls), 2, "one attempt plus one retry")
        self.assertEqual(provider.requests_issued, 2)

    def test_explicit_request_budget_is_honoured(self):
        fetcher = _Fetcher(status=200)
        provider = _provider(fetcher)
        provider.request_budget = 3
        provider.search(DiscoveryRequest(query="dj", limit=50), _queries(6))
        self.assertEqual(len(fetcher.calls), 3)
        self.assertEqual(provider.requests_issued, 3)

    def test_success_uses_one_request_per_query(self):
        fetcher = _Fetcher(status=200)
        provider = _provider(fetcher)
        provider.search(DiscoveryRequest(query="dj", limit=50), _queries(5))
        self.assertEqual(provider.requests_issued, 5)
        self.assertEqual(len(fetcher.calls), 5)

    def test_default_retry_setting_is_one(self):
        from discovery.djs import serpapi_provider as mod
        self.assertEqual(mod.DEFAULT_MAX_RETRIES, 1)


class LedgerArithmeticTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "s.db"))
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.repo.close)

    def _seed(self, i: int, started_at: str, queries_run: int,
              provider: str | None = SPEND_PROVIDER) -> None:
        self.repo.record_discovery_job(_job(_run_id(i), started_at,
                                            queries_run, provider))

    def test_fresh_day_grants_the_per_run_budget(self):
        self.assertEqual(reserve_budget(self.repo), SEARCH_REQUESTS_PER_RUN)

    def test_partly_spent_day_grants_the_remainder(self):
        self._seed(1, _now_iso(), 6)
        self.assertEqual(reserve_budget(self.repo),
                         SEARCH_REQUESTS_PER_UTC_DAY - 6)

    def test_spent_day_refuses(self):
        self._seed(1, _now_iso(), SEARCH_REQUESTS_PER_UTC_DAY)
        with self.assertRaises(SpendCapExceeded):
            reserve_budget(self.repo)

    def test_yesterday_does_not_count(self):
        self._seed(1, _now_iso(timedelta(days=-1)), 10)
        self.assertEqual(reserve_budget(self.repo), SEARCH_REQUESTS_PER_RUN)

    def test_other_providers_do_not_count(self):
        self._seed(1, _now_iso(), 50, provider="djs_http_search:example.org")
        self.assertEqual(reserve_budget(self.repo), SEARCH_REQUESTS_PER_RUN)

    def test_queued_reservation_counts_against_the_day(self):
        self._seed(1, _now_iso(), 6, provider=None)  # queued, provider unknown
        self.assertEqual(reserve_budget(self.repo),
                         SEARCH_REQUESTS_PER_UTC_DAY - 6)

    def test_utc_day_boundary_uses_utc(self):
        moment = datetime(2026, 11, 19, 23, 30, tzinfo=timezone.utc)
        self.assertEqual(utc_day(moment), "2026-11-19")
        self.assertEqual(utc_day(moment + timedelta(hours=1)), "2026-11-20")


class SchedulerAndSyncTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "s.db"))
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.repo.close)
        env = mock.patch.dict(os.environ, {"MIE_AUTOMATION_TOKEN": TOKEN})
        env.start()
        self.addCleanup(env.stop)

    def _spend(self, n: int) -> None:
        self.repo.record_discovery_job(_job(_run_id(900), _now_iso(), n))

    def test_scheduler_reserves_then_refuses_when_spent(self):
        from discovery.async_discovery import DiscoveryJobScheduler
        scheduler = DiscoveryJobScheduler(self.repo)
        # Do not start the worker: the queued row is what is under test.
        with mock.patch.object(DiscoveryJobScheduler, "_start"):
            self._spend(6)
            # The first queued job reserves the remaining requests, which
            # fills the day. A second job is refused before anything is queued.
            scheduler.submit(_run_id(1), "dj", {"query": "dj"}, _now_iso())
            queued = self.repo.get_discovery_job(_run_id(1))
            self.assertEqual(queued["queries_run"],
                             SEARCH_REQUESTS_PER_UTC_DAY - 6)
            with self.assertRaises(SpendCapExceeded):
                scheduler.submit(_run_id(2), "dj", {"query": "dj"}, _now_iso())
        self.assertIsNone(self.repo.get_discovery_job(_run_id(2)))

    def test_run_discovery_job_refuses_before_selecting_a_provider(self):
        from discovery.jobs import run_discovery_job
        self._spend(SEARCH_REQUESTS_PER_UTC_DAY)
        with mock.patch("discovery.djs.jobs.select_djs_discovery_provider") \
                as select:
            with self.assertRaises(SpendCapExceeded):
                run_discovery_job(self.repo,
                                  {"organization_type": "dj", "query": "dj"})
        select.assert_not_called()

    def test_discover_endpoint_returns_429_without_a_provider_call(self):
        self._spend(SEARCH_REQUESTS_PER_UTC_DAY)
        provider = mock.Mock()
        provider.configured = True
        with mock.patch("discovery.djs.selector.select_djs_discovery_provider",
                        return_value=provider):
            status, body = dispatch(
                self.repo, "POST", "/api/v1/djs/discover", {},
                json.dumps({"query": "dj", "limit": 5}).encode(), headers=AUTO)
        self.assertEqual(status, 429)
        self.assertEqual(body["error"]["code"], "spend_cap_reached")
        provider.search.assert_not_called()

    def test_discover_endpoint_records_issued_requests(self):
        fetcher = _Fetcher(status=200)
        provider = _provider(fetcher)
        with mock.patch("discovery.djs.selector.select_djs_discovery_provider",
                        return_value=provider):
            status, _ = dispatch(
                self.repo, "POST", "/api/v1/djs/discover", {},
                json.dumps({"query": "dj", "limit": 5}).encode(), headers=AUTO)
        self.assertEqual(status, 200)
        rows = [r for r in self.repo.list_discovery_jobs(limit=10)
                if r["provider"] == SPEND_PROVIDER]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["queries_run"], provider.requests_issued)
        self.assertGreaterEqual(provider.requests_issued, 1)
        self.assertLessEqual(provider.requests_issued,
                             SEARCH_REQUESTS_PER_RUN)

    def test_dj_runner_returns_issued_requests_including_retries(self):
        from discovery.djs.jobs import run_dj_discovery_job
        fetcher = _Fetcher(status=503)
        provider = _provider(fetcher)
        with mock.patch("discovery.djs.jobs.select_djs_discovery_provider",
                        return_value=provider):
            report = run_dj_discovery_job(
                self.repo, {"query": "dj", "limit": 50}, fetcher=None,
                request_budget=SEARCH_REQUESTS_PER_RUN)
        self.assertEqual(report["queries_run"], SEARCH_REQUESTS_PER_RUN)
        self.assertEqual(len(fetcher.calls), SEARCH_REQUESTS_PER_RUN)


if __name__ == "__main__":
    unittest.main()
