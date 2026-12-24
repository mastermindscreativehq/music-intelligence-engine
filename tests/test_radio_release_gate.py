"""Radio Station Intelligence v2: release gate, admin review and contracts.

* Shadow mode (default): releases behave as before; ineligible stations are
  reported, never refused.
* Enforcement on: free_pool / pro_pool need an eligible stored assessment; an
  override needs a written reason, marks an exceptional release and writes a
  separate audit row. Nothing ever turns unverified evidence into VERIFIED.
* DJ and industry releases are untouched by the gate.
* Reassessment dry runs write nothing.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from backend import admin_ops
from backend.app import create_app
from backend.contracts import station_detail, station_summary
from backend.routes import dispatch
from database.service import PersistenceService
from discovery.radio import reassess
from djs import service as dj_service
from tests.entitlement_helpers import make_user
from tests.test_phase6_database_api import kzow
from tests.test_phase8_submissions import _identity_key

ENFORCE = {"MIE_RADIO_ASSESSMENT_ENFORCE": "1"}


def _assessment(eligible_free: bool, eligible_pro: bool,
                status: str = "VERIFIED") -> dict:
    failed = [] if eligible_free else ["station_identity is NEEDS_REVIEW"]
    pro_failed = [] if eligible_pro else failed + [
        "pro_pool needs a VERIFIED submission route or a VERIFIED named "
        "music/programme contact"]
    return {"version": 1, "assessed_at": "2026-12-20T00:00:00+00:00",
            "status": status, "claims": {"contacts": []},
            "score": {"total": 50, "components": {}},
            "eligibility": {"free_pool": {"eligible": eligible_free,
                                          "failed": failed},
                            "pro_pool": {"eligible": eligible_pro,
                                         "failed": pro_failed}},
            "missing": [], "stale": []}


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = PersistenceService(
            os.path.join(self._tmp.name, "gate.sqlite"))
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.storage.close)
        self.admin, self.admin_headers = make_user(
            self.storage, "admin@gate.org", plan="label", is_admin=True)
        self.starter, self.starter_headers = make_user(
            self.storage, "starter@gate.org", plan="free")
        self.keys = {}
        records = []
        for slot in ("good", "weak", "fresh"):
            record = json.loads(json.dumps(kzow()).replace(
                "www.kzow.example", f"www.{slot}-gate-radio.org"))
            record["station_id"] = f"st-{slot}"
            record["name"] = f"Station {slot}"
            records.append(record)
        self.storage.ingest_intelligence(records, source="tests")
        for slot, record in zip(("good", "weak", "fresh"), records):
            self.keys[slot] = _identity_key(record)
        self.storage.set_station_assessment(
            self.keys["good"], _assessment(True, True), "VERIFIED",
            "2026-12-20T00:00:00+00:00")
        self.storage.set_station_assessment(
            self.keys["weak"], _assessment(False, False, "NEEDS_REVIEW"),
            "NEEDS_REVIEW", "2026-12-20T00:00:00+00:00")

    def actor(self):
        return {"user_id": self.admin["user_id"], "email": "admin@gate.org",
                "is_admin": True}

    def release(self, slot, tier, **extra):
        return admin_ops.vault_release(self.storage, self.actor(), {
            "category": "stations", "target_ids": [self.keys[slot]],
            "visibility_tier": tier, **extra})

    def audit(self, action):
        rows, _total = self.storage.list_admin_audit(action=action, limit=50)
        return rows

    def tier(self, slot):
        return self.storage.record_visibility("stations", self.keys[slot])[0]


class ShadowMode(_Fixture):
    def test_ineligible_release_still_succeeds_and_is_reported(self):
        result = self.release("weak", "free_pool")
        self.assertEqual(self.tier("weak"), "free_pool")
        gate = result["release_gate"]
        self.assertFalse(gate["enforced"])
        self.assertEqual(gate["mode"], "shadow")
        self.assertEqual(gate["ineligible"][0]["record_id"], self.keys["weak"])
        self.assertEqual(self.audit("vault.release.exceptional"), [])


class Enforced(_Fixture):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, ENFORCE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_eligible_station_releases_normally(self):
        result = self.release("good", "pro_pool")
        self.assertEqual(self.tier("good"), "pro_pool")
        self.assertEqual(result["release_gate"]["exceptional"], [])

    def test_ineligible_station_is_refused_and_nothing_changes(self):
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.release("weak", "free_pool")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "release_gate_failed")
        self.assertEqual(self.tier("weak"), "vault_only")
        self.assertEqual(self.audit("vault.release"), [])

    def test_unassessed_station_is_refused(self):
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.release("fresh", "free_pool")
        self.assertIn("not yet assessed", json.dumps(ctx.exception.details))

    def test_pro_pool_needs_pro_eligibility(self):
        self.storage.set_station_assessment(
            self.keys["weak"], _assessment(True, False), "VERIFIED",
            "2026-12-20T00:00:00+00:00")
        self.release("weak", "free_pool")
        with self.assertRaises(admin_ops.OpError):
            self.release("weak", "pro_pool")

    def test_override_needs_a_real_reason(self):
        with self.assertRaises(admin_ops.OpError) as ctx:
            self.release("weak", "free_pool", override_reason="ok")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.tier("weak"), "vault_only")

    def test_override_is_exceptional_audited_and_never_verifies(self):
        reason = "Label partner confirmed the station by phone"
        result = self.release("weak", "free_pool", override_reason=reason)
        self.assertEqual(result["release_gate"]["exceptional"],
                         [self.keys["weak"]])
        row = self.storage.get_station(self.keys["weak"])
        marker = row["raw_metadata"]["exceptional_release"]
        self.assertTrue(marker["active"])
        self.assertEqual(marker["reason"], reason)
        self.assertEqual(marker["tier"], "free_pool")
        # Evidence untouched.
        self.assertEqual(row["assessment_status"], "NEEDS_REVIEW")
        self.assertFalse(row["intelligence_assessment"]["eligibility"]
                         ["free_pool"]["eligible"])
        rows = self.audit("vault.release.exceptional")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["target_id"], self.keys["weak"])
        # Separately identifiable in the admin queue.
        queue = admin_ops.station_queue(self.storage, {"state": "exceptional"})
        self.assertEqual([i["identity_key"] for i in queue["items"]],
                         [self.keys["weak"]])
        # Public projection shows the flag but not the reason or actor.
        detail = station_detail(row)
        self.assertTrue(detail["exceptional_release"])
        public = detail["raw_metadata"]["exceptional_release"]
        self.assertNotIn("reason", public)
        self.assertNotIn("actor_id", public)
        self.assertEqual(detail["verification_status"], "NEEDS_REVIEW")
        self.assertNotEqual(detail["research_status"], "verified")

    def test_return_to_vault_clears_exceptional_marker(self):
        self.release("weak", "free_pool",
                     override_reason="Temporary exception for a showcase")
        self.release("weak", "vault_only")
        row = self.storage.get_station(self.keys["weak"])
        self.assertNotIn("exceptional_release", row["raw_metadata"])

    def test_dj_and_industry_releases_are_not_gated(self):
        dj = dj_service.create_dj(self.storage, payload={
            "name": "DJ Gate", "role": "host", "source_urls":
            ["https://dj-gate.org/"], "channels": []})
        admin_ops.vault_release(self.storage, self.actor(), {
            "category": "djs", "target_ids": [dj["dj_id"]],
            "visibility_tier": "pro_pool"})
        self.assertEqual(self.storage.record_visibility("djs", dj["dj_id"])[0],
                         "pro_pool")

    def test_research_status_follows_assessment_when_enforced(self):
        good = self.storage.get_station(self.keys["good"])
        weak = self.storage.get_station(self.keys["weak"])
        self.assertEqual(station_summary(good)["research_status"], "verified")
        self.assertNotEqual(station_summary(weak)["research_status"],
                            "verified")


class ReviewActions(_Fixture):
    def test_approve_records_review_without_changing_evidence(self):
        before = self.storage.get_station(self.keys["weak"])
        result = admin_ops.station_approve(
            self.storage, self.actor(), self.keys["weak"],
            {"reason": "Checked the station website manually"})
        after = self.storage.get_station(self.keys["weak"])
        self.assertEqual(result["review"]["decision"], "approved")
        self.assertEqual(after["assessment_status"],
                         before["assessment_status"])
        self.assertEqual(after["intelligence_assessment"],
                         before["intelligence_assessment"])
        self.assertEqual(len(self.audit("station.approve")), 1)
        # Approval does not open the gate.
        with mock.patch.dict(os.environ, ENFORCE):
            with self.assertRaises(admin_ops.OpError):
                self.release("weak", "free_pool")

    def test_approve_requires_reason_and_assessment(self):
        with self.assertRaises(admin_ops.OpError):
            admin_ops.station_approve(self.storage, self.actor(),
                                      self.keys["weak"], {"reason": "short"})
        with self.assertRaises(admin_ops.OpError) as ctx:
            admin_ops.station_approve(self.storage, self.actor(),
                                      self.keys["fresh"],
                                      {"reason": "Looks like a real station"})
        self.assertEqual(ctx.exception.code, "not_assessed")

    def test_reject_is_reversible_exclusion_and_audited(self):
        result = admin_ops.station_reject(
            self.storage, self.actor(), self.keys["good"],
            {"reason": "Duplicate of another station record"})
        self.assertEqual(result["assessment_status"], "REJECTED")
        self.assertIsNotNone(self.storage.get_station(self.keys["good"]))
        self.assertEqual(len(self.audit("station.reject")), 1)
        admin_ops.station_reject(
            self.storage, self.actor(), self.keys["good"],
            {"reason": "Reinstated after a second look", "active": False})
        row = self.storage.get_station(self.keys["good"])
        self.assertFalse(row["raw_metadata"]["exclusion"]["active"])
        self.assertNotEqual(row["assessment_status"], "REJECTED")

    def test_review_reason_is_not_public(self):
        admin_ops.station_approve(
            self.storage, self.actor(), self.keys["good"],
            {"reason": "Internal note about this station"})
        detail = station_detail(self.storage.get_station(self.keys["good"]))
        self.assertNotIn("Internal note", json.dumps(detail))


class Reassessment(_Fixture):
    def test_dry_run_writes_nothing(self):
        before = {k: self.storage.get_station(k) for k in self.keys.values()}
        report = reassess.dry_run_report(self.storage)
        self.assertEqual(report["stations_assessed"], 3)
        self.assertEqual(report["mode"], "dry_run")
        for key, row in before.items():
            self.assertEqual(self.storage.get_station(key), row)

    def test_reverify_transient_failure_keeps_stored_qualification(self):
        before = self.storage.get_station(self.keys["good"])
        outcome = mock.Mock(is_transient_network_failure=True,
                            proposed_verdict="needs_review")
        outcome.to_dict.return_value = {"transient": True}
        steps = reassess.reverify_station(
            self.storage, self.keys["good"], fetcher=object(),
            requalify_fn=lambda *_a, **_k: outcome)
        after = self.storage.get_station(self.keys["good"])
        self.assertFalse(steps["qualification_written"])
        self.assertNotIn("enrichment", steps)
        self.assertEqual(after["raw_metadata"].get("qualification"),
                         before["raw_metadata"].get("qualification"))

    def test_reassess_writes_only_assessment_columns(self):
        before = self.storage.get_station(self.keys["fresh"])
        assessment = reassess.reassess_station(self.storage, self.keys["fresh"])
        after = self.storage.get_station(self.keys["fresh"])
        self.assertIsNotNone(assessment)
        self.assertEqual(after["assessment_status"], assessment["status"])
        for field in ("name", "website", "genres", "raw_metadata",
                      "confidence_score", "status"):
            self.assertEqual(after[field], before[field], field)


class Endpoints(_Fixture):
    def _call(self, server, method, path, headers, body=None):
        if server == "fastapi":
            client = TestClient(create_app(self.storage),
                                raise_server_exceptions=False)
            r = client.request(method, path, headers=headers or {},
                               json=body)
            return r.status_code, r.json()
        raw = json.dumps(body).encode() if body is not None else None
        return dispatch(self.storage, method, path, {}, raw, headers=headers)

    def test_queue_and_actions_on_both_servers(self):
        key = self.keys["weak"]
        for server in ("fastapi", "stdlib"):
            with self.subTest(server=server):
                status, env = self._call(
                    server, "GET", "/api/v1/admin/stations/queue",
                    self.admin_headers)
                self.assertEqual(status, 200, env)
                self.assertIn(key, [i["identity_key"]
                                    for i in env["data"]["items"]])
                status, env = self._call(
                    server, "POST", f"/api/v1/admin/stations/{key}/reassess",
                    self.admin_headers, {"mode": "stored"})
                self.assertEqual(status, 200, env)
                status, _env = self._call(
                    server, "POST", f"/api/v1/admin/stations/{key}/approve",
                    self.starter_headers, {"reason": "Not allowed for me"})
                self.assertEqual(status, 403)
                status, env = self._call(
                    server, "GET", "/api/v1/admin/serpapi/usage",
                    self.admin_headers)
                self.assertEqual(status, 200, env)

    def test_release_gate_error_reaches_the_client(self):
        with mock.patch.dict(os.environ, ENFORCE):
            for server in ("fastapi", "stdlib"):
                with self.subTest(server=server):
                    status, env = self._call(
                        server, "POST", "/api/v1/admin/vault/release",
                        self.admin_headers,
                        {"category": "stations",
                         "target_ids": [self.keys["weak"]],
                         "visibility_tier": "free_pool"})
                    self.assertEqual(status, 409, env)
                    self.assertEqual(env["error"]["code"],
                                     "release_gate_failed")
                    self.assertTrue(env["error"]["details"])


if __name__ == "__main__":
    unittest.main()
