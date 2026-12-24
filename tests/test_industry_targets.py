"""Unit coverage for US music-industry target discovery and persistence."""

from __future__ import annotations

import os
import json
import tempfile
import unittest
from unittest import mock

from backend.routes import dispatch
from tests.entitlement_helpers import as_operator, make_user, operator_headers

# Directory reads are entitlement-scoped (auth.entitlements). These tests
# exercise data behaviour, so calls without explicit headers run as the
# admin operator; explicit headers (anonymous checks) are kept as written.
dispatch = as_operator(dispatch)
from database.service import PersistenceService
from crawler.http import FetchResult
from discovery.industry_targets.jobs import run_industry_target_job
from discovery.industry_targets.pipeline import (
    IndustryTargetsDiscoveryEngine,
    _extract_observed_channels,
    normalize_category,
)
from discovery.models import DiscoveryRequest, DiscoveryResult
from discovery.spend import reserve_budget
from discovery.jobs import execute_discovery_job
from outreach import service as outreach_service


class IndustryTargetPipelineTests(unittest.TestCase):
    def test_daily_budget_reads_environment_at_runtime(self):
        repo = mock.Mock()
        repo.list_discovery_jobs.return_value = []
        repo.list_discovery_jobs_for_budget.return_value = []
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_DAILY_REQUEST_BUDGET": "2"}):
            self.assertEqual(reserve_budget(repo), 2)
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_DAILY_REQUEST_BUDGET": "6"}):
            self.assertEqual(reserve_budget(repo), 6)

    def test_preflight_failure_does_not_consume_reserved_requests(self):
        storage = PersistenceService(":memory:")

        def fail_before_provider(*args, **kwargs):
            raise RuntimeError("validation failed before provider")

        try:
            with mock.patch.dict("discovery.jobs._RUNNERS",
                                {"music_blog": fail_before_provider}, clear=True):
                with self.assertRaises(RuntimeError):
                    execute_discovery_job(
                        storage, "job_" + "e" * 24, "music_blog",
                        {"query": "music", "limit": 1},
                        record_running=True, reserved_requests=1)
            row = storage.get_discovery_job("job_" + "e" * 24)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["queries_run"], 0)
        finally:
            storage.close()

    def test_category_normalization(self):
        self.assertEqual(normalize_category(" Music Blogs "), "music_blog")
        self.assertEqual(normalize_category("A&R"), "label_ar")
        with self.assertRaises(ValueError):
            normalize_category("radio_station")

    def test_us_only_enforcement_and_channel_provenance(self):
        provider = mock.Mock()
        engine = IndustryTargetsDiscoveryEngine(provider, fetcher=lambda _: None)
        with self.assertRaises(ValueError):
            engine.run(DiscoveryRequest(query="music", country="CA"),
                       category="music_blog")

        channels = _extract_observed_channels(
            "Send music to hello@example.org", "https://target.example/about",
            [
                "https://www.instagram.com/target",
                "https://target.example/contact",
                "https://target.example/submit-music",
            ],
            ["submissions@example.org"],
        )
        self.assertEqual(
            {(row["channel"], row["value"], row["source_url"])
             for row in channels},
            {
                ("email", "hello@example.org", "https://target.example/about"),
                ("email", "submissions@example.org", "https://target.example/about"),
                ("instagram", "https://www.instagram.com/target",
                 "https://target.example/about"),
                ("contact_page", "https://target.example/contact",
                 "https://target.example/contact"),
                ("submission_page", "https://target.example/submit-music",
                 "https://target.example/submit-music"),
            },
        )

    def test_playlist_qualification_survives_forbidden_page_without_channels(self):
        url = "https://curator.example/submit"
        candidate = {
            "title": "Indie Pop Spotify Playlist Curator",
            "url": url,
            "source": "serpapi_google",
            "snippet": "Submit new music to our independent playlist.",
        }

        class Provider:
            failures = []

            def search(self, request, queries):
                from discovery.models import Candidate
                return [Candidate(**candidate)]

        engine = IndustryTargetsDiscoveryEngine(
            Provider(),
            fetcher=lambda page: FetchResult(
                url=page, status=403, error_kind="http_status",
                error_message="HTTP 403"),
        )
        result = engine.run(
            DiscoveryRequest(query="indie pop", country="US", limit=1),
            category="playlist_curator")
        self.assertEqual(len(result.records), 1)
        self.assertEqual(result.records[0]["category"], "playlist_curator")
        self.assertEqual(result.records[0]["source_urls"], [url])
        self.assertEqual(result.records[0]["channels"], [])
class IndustryTargetStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.storage = PersistenceService(os.path.join(self.tmp.name, "targets.db"))

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_save_list_channels_and_delete_are_idempotent(self):
        record = {
            "target_id": "tgt_" + "a" * 24,
            "category": "music_blog",
            "name": "Example Music Blog",
            "country": " us ",
            "genres": ["rock"],
            "formats": [],
            "source_urls": ["https://example.org"],
            "verification": {"discovered": True},
            "discovered_at": "2026-01-01T00:00:00+00:00",
            "last_observed_at": "2026-01-01T00:00:00+00:00",
            "last_stored_at": "2026-01-01T00:00:00+00:00",
        }
        channels = [
            {"channel": "email", "value": " editor@example.org ",
             "source_url": "https://example.org/contact"},
            {"channel": "website", "value": "https://example.org", "source_url": ""},
        ]
        self.storage.save_industry_target(record, channels)
        self.storage.save_industry_target(record, channels)

        rows, total = self.storage.list_industry_targets(
            category="MUSIC_BLOG", country="us", limit=10)
        self.assertEqual(total, 1)
        self.assertEqual(rows[0]["country"], "US")
        self.assertEqual(rows[0]["genres"], ["rock"])
        self.assertEqual(rows[0]["verification"], {"discovered": True})
        self.assertEqual(self.storage.get_industry_target_channels(record["target_id"]), [{
            "channel": "email", "value": "editor@example.org",
            "source_url": "https://example.org/contact", "verified_at": None,
        }])

        self.assertEqual(self.storage.delete_industry_target(record["target_id"]),
                         record["target_id"])
        self.assertEqual(self.storage.delete_industry_target(record["target_id"]), None)
        self.assertEqual(self.storage.list_industry_targets(country="US")[1], 0)


class IndustryTargetJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.storage = PersistenceService(os.path.join(self.tmp.name, "jobs.db"))

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_job_normalizes_category_and_is_idempotent(self):
        record = {
            "target_id": "tgt_" + "b" * 24,
            "category": "music_blog", "name": "Blog", "country": "US",
            "genres": [], "formats": [], "source_urls": ["https://blog.example"],
            "verification": {}, "channels": [],
        }
        result = DiscoveryResult(
            request={"country": "US"}, queries=["q"], started_at="now",
            records=[record], completed_at="later")
        provider = mock.Mock(configured=True, requests_issued=1)
        with mock.patch(
                "discovery.industry_targets.jobs.create_default_target_engine",
                return_value=(mock.Mock(run=mock.Mock(return_value=result)), provider)):
            first = run_industry_target_job(
                self.storage, {"query": "music", "country": "US", "limit": 3},
                category="blogs", request_budget=1)
            second = run_industry_target_job(
                self.storage, {"query": "music", "country": "US", "limit": 3},
                category="blogs", request_budget=1)
        self.assertEqual(first["records_ingested"], 1)
        self.assertEqual(second["duplicates"], 1)
        self.assertEqual(self.storage.list_industry_targets(country="US")[1], 1)


class IndustryTargetRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.storage = PersistenceService(os.path.join(self.tmp.name, "routes.db"))
        self.blog_id = "tgt_" + "c" * 24
        self.label_id = "tgt_" + "d" * 24
        self.storage.save_industry_target({
            "target_id": self.blog_id, "category": "music_blog",
            "name": "US Blog", "country": "US", "genres": [],
            "formats": [], "source_urls": ["https://blog.example"],
            "verification": {},
        }, [{"channel": "email", "value": "editor@blog.example",
             "source_url": "https://blog.example/contact"}])
        self.storage.save_industry_target({
            "target_id": self.label_id, "category": "label_ar",
            "name": "US Label", "country": "US", "genres": [],
            "formats": [], "source_urls": ["https://label.example"],
            "verification": {},
        })

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    def test_get_industry_targets_filters_and_includes_channels(self):
        status, body = dispatch(
            self.storage, "GET", "/api/v1/industry-targets",
            {"category": ["music_blog"], "country": ["US"],
             "limit": ["10"], "offset": ["0"]})
        self.assertEqual(status, 200, body)
        data = body["data"]
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["industry_targets"][0]["target_id"], self.blog_id)
        self.assertEqual(data["industry_targets"][0]["channel_count"], 1)
        self.assertEqual(data["industry_targets"][0]["channels"][0]["source_url"],
                         "https://blog.example/contact")

        status, body = dispatch(
            self.storage, "GET", f"/api/v1/industry-targets/{self.blog_id}/channels",
            {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["total"], 1)

    def test_fastapi_production_entrypoint_serves_industry_targets(self):
        """The Railway ASGI entrypoint must register this route itself."""
        from fastapi.testclient import TestClient
        from backend.app import create_app

        client = TestClient(create_app(self.storage),
                            raise_server_exceptions=False,
                            headers=operator_headers(self.storage))
        response = client.get(
            "/api/v1/industry-targets", params={"country": "US"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["data"]["total"], 2)
        blog = next(item for item in body["data"]["industry_targets"]
                    if item["target_id"] == self.blog_id)
        self.assertEqual(blog["channels"][0]["source_url"],
                         "https://blog.example/contact")

    def test_delete_industry_target_is_admin_only_and_deletes(self):
        status, body = dispatch(
            self.storage, "DELETE", f"/api/v1/industry-targets/{self.blog_id}",
            {}, headers={})
        self.assertEqual(status, 401, body)

        # Phase 0: a signed-in non-admin may not delete shared records.
        _user, starter = make_user(self.storage, "starter@targets.org")
        status, body = dispatch(
            self.storage, "DELETE",
            f"/api/v1/industry-targets/{self.blog_id}", {}, headers=starter)
        self.assertEqual(status, 403, body)
        self.assertEqual(len(self.storage.get_industry_target_channels(
            self.blog_id)), 1)

        status, body = dispatch(
            self.storage, "DELETE",
            f"/api/v1/industry-targets/{self.blog_id}", {},
            headers=operator_headers(self.storage))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["target_id"], self.blog_id)
        self.assertEqual(self.storage.get_industry_target_channels(self.blog_id), [])

        status, body = dispatch(
            self.storage, "GET", f"/api/v1/industry-targets/{self.blog_id}", {})
        self.assertEqual(status, 404, body)

    def test_outreach_route_resolves_observed_industry_target_channel(self):
        payload = {
            "recipient": {
                "target_type": "industry_target",
                "target_id": self.blog_id,
            },
            "subject": "New music for consideration",
            "message": "Please consider this release.",
        }
        # The caller is a Starter: the target must be in their pool for the
        # server to resolve its contact (see test_entitlements_matrix).
        self.storage.vault_release("industry_targets", [self.blog_id],
                                   "free_pool")
        with mock.patch("backend.routes._require_session",
                        return_value={"user_id": "user_test"}):
            status, body = dispatch(
                self.storage, "POST", "/api/v1/outreach", {},
                json.dumps(payload).encode("utf-8"), headers={})
        self.assertEqual(status, 201, body)
        recipient = body["data"]["recipient"]
        self.assertEqual(recipient["target_type"], "industry_target")
        self.assertEqual(recipient["identity_key"], self.blog_id)
        self.assertEqual(recipient["email"], "editor@blog.example")
        self.assertEqual(recipient["source_url"], "https://blog.example/contact")

    def test_industry_target_outreach_rejects_unobserved_route(self):
        with self.assertRaises(ValueError):
            outreach_service.create_outreach(self.storage, payload={
                "recipient": {
                    "target_type": "industry_target",
                    "target_id": self.label_id,
                },
            })


if __name__ == "__main__":
    unittest.main()
