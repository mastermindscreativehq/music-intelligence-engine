"""Radio rotation, SerpAPI metering and the zero-cost query cache.

All SerpAPI traffic goes to an in-memory fake web; no live search is made.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest import mock

from crawler.http import FetchResult
from database.service import PersistenceService
from discovery import spend
from discovery.models import DiscoveryRequest
from discovery.radio import rotation
from discovery.radio.jobs import run_radio_discovery_job
from discovery.radio.serpapi_provider import (
    SerpApiSearchRadioProvider,
    cache_key_for,
)
from tests.test_station_research import (
    SERPAPI_API_KEY_ENV,
    SERPAPI_KEY,
    _Web,
    _station_pages,
)

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)


def _search_calls(web) -> list[str]:
    out = []
    for url in web.calls:
        if "engine=google" in url:
            out.extend(urllib.parse.parse_qs(
                urllib.parse.urlsplit(url).query).get("q", []))
    return out


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = PersistenceService(os.path.join(self._tmp.name, "r.db"))
        env = dict(os.environ)
        env[SERPAPI_API_KEY_ENV] = SERPAPI_KEY
        self._env = mock.patch.dict(os.environ, env, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.repo.close()
        self._tmp.cleanup()

    def summary(self):
        return self.repo.serpapi_usage_summary(since_day="2000-01-01")[
            "month_to_date"].get("radio", {})


class RotationPlanning(_Base):
    def test_cells_are_deterministic_and_fresh_first(self):
        a = rotation.next_cells({}, 5, now=NOW)
        b = rotation.next_cells({}, 5, now=NOW)
        self.assertEqual([c.key for c in a], [c.key for c in b])
        used = {a[0].key: NOW.isoformat()}
        c = rotation.next_cells(used, 5, now=NOW)
        self.assertNotIn(a[0].key, [x.key for x in c])

    def test_cell_round_trips_through_the_job_envelope(self):
        cell = rotation.next_cells({}, 1, now=NOW)[0]
        envelope = cell.job_envelope()
        self.assertEqual(envelope["organization_type"], "radio")
        parsed = rotation.cell_from_patterns(envelope["patterns"])
        self.assertEqual(parsed.key, cell.key)
        self.assertIsNone(rotation.cell_from_patterns(["something else"]))

    def test_queued_cells_are_not_planned_twice(self):
        submitted = []

        def submit(run_id, org_type, config, started_at, *, want=None):
            submitted.append(config)
            self.repo.record_discovery_job({
                "run_id": run_id, "organization_type": org_type,
                "config": config, "provider": None, "status": "queued",
                "queries_run": want or 0, "candidates_found": 0,
                "records_ingested": 0, "duplicates": 0, "failures": 0,
                "error": None, "started_at": started_at, "completed_at": None})

        first = rotation.submit_rotation(self.repo, submit, max_jobs=2)
        second = rotation.submit_rotation(self.repo, submit, max_jobs=2)
        keys = [j["cell"] for j in first["submitted"] + second["submitted"]]
        self.assertEqual(len(keys), 4)
        self.assertEqual(len(set(keys)), 4)
        self.assertEqual(first["requests_per_job"],
                         rotation.queries_per_cell() + 1)

    def test_rotation_stops_at_the_budget(self):
        calls = []

        def submit(run_id, org_type, config, started_at, *, want=None):
            calls.append(run_id)
            if len(calls) > 1:
                raise spend.SpendCapExceeded("radio allocation spent")

        result = rotation.submit_rotation(self.repo, submit, max_jobs=5)
        self.assertEqual(len(result["submitted"]), 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("radio allocation spent", result["refused"])

    def test_rotation_uses_the_real_radio_budget(self):
        # Radio's share of a 9/day pool is 3; with want=3 only one job fits
        # before the release hour.
        from discovery.async_discovery import DiscoveryJobScheduler
        with mock.patch.dict(os.environ, {
                "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "9000",
                "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "9",
                "MIE_SERPAPI_POOL_RELEASE_HOUR": "24",
                "MIE_RADIO_QUERIES_PER_CELL": "2"}):
            scheduler = DiscoveryJobScheduler(self.repo, fetcher=_Web())
            with mock.patch.object(scheduler, "_start"):   # no worker thread
                result = rotation.submit_rotation(
                    self.repo, scheduler.submit, max_jobs=3)
        self.assertEqual(len(result["submitted"]), 1)
        self.assertIsNotNone(result["refused"])


class MeteredRotationJob(_Base):
    def _run(self, web, patterns=None):
        config = {"query": "community radio", "organization_type": "radio",
                  "limit": 25}
        if patterns is not None:
            config["patterns"] = patterns
        config.pop("organization_type")
        return run_radio_discovery_job(self.repo, config, fetcher=web)

    def test_rotation_cell_drives_queries_and_is_ledgered(self):
        from discovery.jobs import prepare_discovery_job
        cell = rotation.parse_cell("indie|United States|community|-|music submissions")
        web = _Web(pages=_station_pages())
        # Exactly the config the rotation endpoint submits.
        _org, config = prepare_discovery_job(cell.job_envelope())
        report = run_radio_discovery_job(self.repo, config, fetcher=web)
        queries = _search_calls(web)
        self.assertTrue(queries)
        self.assertLessEqual(len(queries), rotation.queries_per_cell())
        self.assertTrue(all("indie" in q for q in queries), queries)
        self.assertEqual(report["rotation_cell"], cell.key)
        live = self.summary()
        self.assertEqual(live.get("live_attempts"), len(queries))
        self.assertIn(cell.key, self.repo.serpapi_cells_last_used())
        # Geo-targeting for a rotation country.
        search_urls = [u for u in web.calls if "engine=google" in u]
        self.assertTrue(all("gl=us" in u for u in search_urls))

    def test_second_identical_run_is_served_from_cache_at_zero_cost(self):
        self._run(_Web(pages=_station_pages()))
        first = self.summary().get("live_attempts", 0)
        web = _Web(pages=_station_pages())
        report = self._run(web)
        self.assertEqual(_search_calls(web), [])
        self.assertGreater(report["cache_hits"], 0)
        self.assertEqual(self.summary().get("live_attempts", 0), first)
        self.assertEqual(self.summary().get("cache_hit"), report["cache_hits"])
        self.assertGreaterEqual(report["duplicates"], 1)

    def test_cache_key_never_contains_the_api_key(self):
        key = cache_key_for("community radio", {"gl": "us"})
        self.assertNotIn(SERPAPI_KEY, key)
        self._run(_Web(pages=_station_pages()))
        dump = json.dumps(self.repo._conn.execute(
            "SELECT * FROM serpapi_query_cache").fetchall().__repr__())
        self.assertNotIn(SERPAPI_KEY, dump)

    def test_cache_disabled_by_ttl_zero(self):
        with mock.patch.dict(os.environ, {"MIE_SERPAPI_CACHE_TTL_DAYS": "0"}):
            self._run(_Web(pages=_station_pages()))
            web = _Web(pages=_station_pages())
            self._run(web)
        self.assertTrue(_search_calls(web))

    def test_assessment_stage_runs_after_ingest(self):
        report = self._run(_Web(pages=_station_pages()))
        self.assertGreaterEqual(report["assessed"], 1)
        row = self.repo.get_station("domain:kqxr.example")
        self.assertIsNotNone(row["assessment_status"])
        self.assertIsInstance(row["intelligence_assessment"], dict)


class _FlakySearch:
    """SerpAPI double: first attempt per query fails (HTTP 500), then OK."""

    def __init__(self):
        self.calls = []
        self.seen = set()

    def fetch(self, url, timeout=None, **kw):
        self.calls.append(url)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]
        if q not in self.seen:
            self.seen.add(q)
            return FetchResult(url=url, status=500, error_kind="http_status",
                               error_message="HTTP 500")
        return FetchResult(url=url, status=200, content_type="application/json",
                           body=json.dumps({"organic_results": []}),
                           final_url=url)


class RetryAccounting(_Base):
    def test_failed_attempts_and_retries_are_counted(self):
        provider = SerpApiSearchRadioProvider(
            base_url="https://serpapi.example/search", api_key=SERPAPI_KEY,
            fetcher=_FlakySearch())
        provider.usage_sink = self.repo
        with mock.patch("time.sleep"):
            provider.search(DiscoveryRequest(query="community radio"),
                            ["community radio station"])
        mtd = self.summary()
        self.assertEqual(mtd.get("live_error"), 1)
        self.assertEqual(mtd.get("live_ok"), 1)
        self.assertEqual(mtd.get("live_attempts"), 2)


class ManualJobsUnchanged(_Base):
    def test_manual_job_without_patterns_keeps_existing_queries(self):
        from discovery.radio.queries import build_radio_queries
        web = _Web(pages=_station_pages())
        run_radio_discovery_job(self.repo, {"query": "community radio",
                                            "station_type": "community",
                                            "limit": 25}, fetcher=web)
        expected = set(build_radio_queries(DiscoveryRequest(
            query="community radio", station_type="community", limit=25)))
        self.assertTrue(expected.issubset(set(_search_calls(web))))


if __name__ == "__main__":
    unittest.main()
