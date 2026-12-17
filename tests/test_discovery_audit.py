"""Discovery audit report (D2) and the needs-review filter (D3).

Filter tests drive the stdlib dispatcher with the same query parameters the
frontend sends (qualification_status / review_status). Before the fix, every
explicit needs-review or excluded filter returned zero rows, because the
default hide removed the very rows the filter asked for.

Audit tests check counts, provenance, duplicate candidates, the backlog, and
that the report is read-only and makes no network calls.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from backend.routes import dispatch
from tests.entitlement_helpers import as_operator

# Directory reads are entitlement-scoped (auth.entitlements); these tests
# cover data behaviour, so calls without explicit headers run as the admin
# operator. Calls that pass headers (anonymous checks) are unchanged.
dispatch = as_operator(dispatch)
from database.service import PersistenceService
from discovery.audit import build_discovery_audit
from djs import service as dj_service

TOKEN = "AUDIT-TEST-TOKEN-19c4"
AUTO = {"Authorization": f"Bearer {TOKEN}"}
ENV = {"MIE_AUTOMATION_TOKEN": TOKEN}

KEPT = "domain:kept-radio.org"
REVIEW = "domain:review-radio.org"
REJECTED = "domain:rejected-radio.org"
EXCLUDED = "domain:excluded-radio.org"
UNQUAL = "domain:unqualified-radio.org"
TWIN_A = "domain:twin-one.org"
TWIN_B = "domain:twin-two.org"


def _station(key: str, name: str, verdict: str | None,
             source_urls: list | None = None, **raw) -> dict:
    metadata = dict(raw)
    if verdict is not None:
        metadata["qualification"] = {"verdict": verdict, "kind": "station_site",
                                     "reason": "", "evidence": []}
    host = key.split(":", 1)[1]
    record = {
        "identity_key": key, "name": name,
        "organization_type": "radio_station",
        "website": f"https://{host}/", "status": "enriched",
        "genres": ["rock"], "formats": ["music"], "country": "US",
        "confidence_score": 0.9, "raw_metadata": metadata,
    }
    if source_urls is not None:
        record["source_urls"] = source_urls
    return record


class _FilterBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "a.db"))
        self.repo.ingest_intelligence([
            _station(KEPT, "Kept Radio", "qualified"),
            _station(REVIEW, "Review Radio", "needs_review"),
            _station(REJECTED, "Rejected Radio", "rejected"),
            _station(EXCLUDED, "Excluded Radio", "qualified"),
            _station(UNQUAL, "Unqualified Radio", None),
        ], source="audit-test")
        self.assertTrue(self.repo.set_station_exclusion(EXCLUDED, {
            "active": True, "mechanism": "test", "reason": "test",
            "bucket": "denied_host", "decision_source": "test",
            "applied_at": "2026-02-01T00:00:00+00:00",
        }))

    def tearDown(self):
        self.repo.close()
        self._tmp.cleanup()

    def _keys(self, **query) -> list[str]:
        params = {k: [v] for k, v in query.items()}
        status, body = dispatch(self.repo, "GET", "/api/v1/stations", params)
        self.assertEqual(status, 200, body)
        return sorted(s["identity_key"] for s in body["data"]["stations"])


class NeedsReviewFilterTests(_FilterBase):
    def test_default_listing_hides_review_rejected_and_excluded(self):
        self.assertEqual(self._keys(), sorted([KEPT, UNQUAL]))

    def test_qualification_needs_review_returns_the_review_rows(self):
        self.assertEqual(self._keys(qualification_status="needs_review"),
                         [REVIEW])

    def test_qualification_needs_review_alias_forms(self):
        for value in ("review", "needs-review"):
            self.assertEqual(self._keys(qualification_status=value), [REVIEW])

    def test_review_status_needs_review_returns_the_review_rows(self):
        self.assertEqual(self._keys(review_status="needs_review"), [REVIEW])

    def test_qualification_rejected_returns_the_rejected_rows(self):
        self.assertEqual(self._keys(qualification_status="rejected"),
                         [REJECTED])

    def test_review_status_excluded_returns_operator_excluded(self):
        self.assertEqual(self._keys(review_status="excluded"), [EXCLUDED])

    def test_qualified_filter_still_hides_operator_excluded(self):
        # EXCLUDED is qualified, but an operator exclusion stays hidden
        # unless the filter names it.
        self.assertEqual(self._keys(qualification_status="qualified"), [KEPT])

    def test_reviewed_bucket_excludes_needs_review_and_keeps_default_hide(self):
        self.assertEqual(self._keys(review_status="reviewed"),
                         sorted([KEPT, UNQUAL]))

    def test_needs_review_combined_with_text_search(self):
        status, body = dispatch(self.repo, "GET", "/api/v1/stations", {
            "qualification_status": ["needs_review"], "q": ["Review"]})
        self.assertEqual(status, 200)
        self.assertEqual([s["identity_key"] for s in body["data"]["stations"]],
                         [REVIEW])

    def test_quarantined_count_reflects_the_rows_hidden(self):
        status, body = dispatch(self.repo, "GET", "/api/v1/stations", {})
        self.assertEqual(status, 200)
        # REVIEW, REJECTED and EXCLUDED are hidden by the default listing.
        self.assertEqual(body["data"]["quarantined_excluded"], 3)
        status, body = dispatch(self.repo, "GET", "/api/v1/stations",
                                {"qualification_status": ["needs_review"]})
        self.assertEqual(body["data"]["quarantined_excluded"], 0)


class DiscoveryAuditTests(_FilterBase):
    def setUp(self):
        super().setUp()
        self.repo.ingest_intelligence([
            _station(TWIN_A, "Twin Radio 88.1", "qualified",
                     source_urls=["https://twin-one.org/about"]),
            _station(TWIN_B, "twin radio 88.1", "qualified"),
        ], source="audit-test")
        dj_service.create_dj(self.repo, payload={
            "name": "Audit DJ", "platform": "Mixcloud",
            "source_urls": ["https://www.mixcloud.com/audit-dj/"],
            "verification": {"classification": {"verdict": "qualified"},
                             "discovered_from": "serpapi_google"},
        })
        self.repo.record_discovery_job({
            "run_id": "job_" + "a" * 24, "organization_type": "dj",
            "config": {"organization_type": "dj", "query": "x"},
            "provider": "serpapi_google", "queries_run": 8,
            "candidates_found": 0, "records_ingested": 0, "duplicates": 0,
            "failures": 1, "status": "completed_with_failures", "error": None,
            "started_at": "2026-09-17T07:21:26+00:00",
            "completed_at": "2026-09-17T07:21:29+00:00"})

    def _audit(self) -> dict:
        with mock.patch.dict(os.environ, ENV, clear=True), \
                mock.patch("socket.create_connection",
                           side_effect=AssertionError("network")):
            return build_discovery_audit(self.repo)

    def test_station_counts_and_verdicts(self):
        stations = self._audit()["stations"]
        self.assertEqual(stations["total_stored"], 7)
        self.assertEqual(stations["visible_in_listing"], 4)
        self.assertEqual(stations["hidden_by_review_or_exclusion"], 3)
        self.assertEqual(stations["operator_excluded"], 1)
        self.assertEqual(stations["fixtures_hidden"], 0)
        self.assertEqual(stations["by_qualification_verdict"], {
            "needs_review": 1, "qualified": 4, "rejected": 1,
            "unqualified": 1})
        self.assertEqual(stations["awaiting_review"]["identity_keys"], [REVIEW])
        self.assertEqual(stations["unqualified"]["identity_keys"], [UNQUAL])
        self.assertEqual(stations["with_source_urls"], 1)

    def test_station_duplicate_candidates(self):
        dupes = self._audit()["duplicates"]["stations"]
        names = [d for d in dupes if d["basis"] == "normalized_name"]
        self.assertEqual(len(names), 1)
        self.assertEqual(sorted(names[0]["ids"]), sorted([TWIN_A, TWIN_B]))

    def test_dj_counts_and_classification(self):
        djs = self._audit()["djs"]
        self.assertEqual(djs["total_stored"], 1)
        self.assertEqual(djs["visible_in_listing"], 1)
        self.assertEqual(djs["by_classification_verdict"], {"qualified": 1})
        self.assertEqual(djs["fixtures_hidden"], 0)
        # Provenance: where the DJ came from and whether a source URL is kept.
        self.assertEqual(djs["by_discovered_from"], {"serpapi_google": 1})
        self.assertEqual(djs["with_source_urls"], 1)

    def test_jobs_report_failed_run_without_inventing_a_cause(self):
        jobs = self._audit()["discovery_jobs"]
        self.assertEqual(jobs["total"], 1)
        self.assertEqual(jobs["by_status"], {"completed_with_failures": 1})
        self.assertIsNone(jobs["recent"][0]["error"])
        self.assertEqual(jobs["recent"][0]["failures"], 1)

    def test_industry_targets_are_reported_supported(self):
        report = self._audit()
        targets = report["industry_targets"]
        self.assertTrue(targets["supported"])
        self.assertTrue(targets["us_only_default"])
        self.assertIn("playlist_curator", targets["categories"])
        self.assertIn("influencer_creator", targets["categories"])

    def test_configuration_reports_booleans_only(self):
        env = dict(ENV, SERPAPI_API_KEY="SERP-VALUE-MUST-NOT-LEAK")
        with mock.patch.dict(os.environ, env, clear=True):
            report = build_discovery_audit(self.repo)
        config = report["configuration"]
        self.assertTrue(config["serpapi_key_configured"])
        self.assertTrue(config["automation_token_configured"])
        self.assertFalse(config["dj_search_base_url_configured"])
        self.assertNotIn("SERP-VALUE-MUST-NOT-LEAK", json.dumps(report))

    def test_report_is_read_only(self):
        tables = ("stations", "djs", "dj_channels", "discovery_jobs",
                  "ingestion_runs", "contacts", "station_emails")

        def snapshot():
            return {t: self.repo._conn.execute(
                f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
                for t in tables}

        before = snapshot()
        self._audit()
        self.assertEqual(snapshot(), before)

    def test_endpoint_returns_report_with_token(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            status, body = dispatch(self.repo, "GET",
                                    "/api/v1/discovery/audit", {}, headers=AUTO)
        self.assertEqual(status, 200)
        self.assertTrue(body["data"]["read_only"])
        self.assertIn("generated_at", body["data"])


class DiscoveredDjProvenanceTests(unittest.TestCase):
    """A DJ found by discovery keeps its ingestion source through storage.

    Uses the real path: a pipeline-shaped record goes through
    ``ingest_dj_discovery`` (the same call the discover endpoint makes), then
    the stored verification and the audit's provenance counts are checked.
    SQLite only; PostgreSQL parity is verified separately.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "p.db"))

    def tearDown(self):
        self.repo.close()
        self._tmp.cleanup()

    def test_discovered_dj_keeps_discovered_from_and_source_url(self):
        record = {
            "name": "Kestrel Mix Collective",
            "role": None,
            "country": "US",
            "genres": [],
            "formats": [],
            "source_urls": ["https://www.kestrelmix.net/"],
            "channels": [],
            "verification": {
                "discovered": True,
                "discovered_from": "serpapi_google",
                "candidate_snippet": "Independent DJ collective",
            },
            "discovered_at": "2026-09-17T07:21:26+00:00",
            "last_observed_at": "2026-09-17T07:21:26+00:00",
        }
        report = dj_service.ingest_dj_discovery(self.repo, [record])
        self.assertEqual(report["created"], 1, report)
        self.assertEqual(report["failures"], [])

        stored = dj_service.list_djs(self.repo, limit=10, offset=0)[0]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["verification"]["discovered_from"],
                         "serpapi_google")
        self.assertEqual(stored[0]["source_urls"],
                         ["https://www.kestrelmix.net/"])

        audit = build_discovery_audit(self.repo)
        self.assertEqual(audit["djs"]["by_discovered_from"],
                         {"serpapi_google": 1})
        self.assertEqual(audit["djs"]["with_source_urls"], 1)
        self.assertEqual(audit["djs"]["total_stored"], 1)

    def test_manually_created_dj_is_reported_as_unknown_provenance(self):
        dj_service.create_dj(self.repo, payload={
            "name": "Manual Entry DJ",
            "verification": {"classification": {"verdict": "qualified"}},
        })
        audit = build_discovery_audit(self.repo)
        self.assertEqual(audit["djs"]["by_discovered_from"], {"unknown": 1})
        self.assertEqual(audit["djs"]["with_source_urls"], 0)


if __name__ == "__main__":
    unittest.main()
