"""Phase 1: Admin Chamber operations, plan report, plan caps, filters.

Runs every behaviour against BOTH servers (FastAPI ``backend.app`` and the
stdlib dispatcher ``backend.routes``) through the matrix fixture, so the two
adapters cannot drift. Offline: SQLite only, no provider is ever called.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from backend.app import create_app
from fastapi.testclient import TestClient
from tests.entitlement_helpers import make_user
from tests.test_entitlements_matrix import SERVERS, _Fixture


class AuditAndUsers(_Fixture):

    def test_plan_change_is_audited_on_both_servers(self):
        for server in SERVERS:
            with self.subTest(server=server):
                target = self.users["pro"]["user_id"]
                status, body = self.call(server, "admin", "PATCH",
                                         f"/api/v1/admin/users/{target}",
                                         body={"plan": "label"})
                self.assertEqual(status, 200, body)
                self.assertEqual(body["data"]["user"]["plan"], "label")
                entries, _total = self.storage.list_admin_audit(action="user.update")
                self.assertEqual(entries[0]["target_id"], target)
                self.assertEqual(entries[0]["actor_email"], "admin@matrix.org")
                self.assertEqual(entries[0]["before_state"]["plan"],
                                 "pro" if server == "fastapi" else "label")
                self.assertEqual(entries[0]["after_state"]["plan"], "label")

    def test_last_admin_cannot_lose_admin_role(self):
        me = self.users["admin"]["user_id"]
        for server in SERVERS:
            with self.subTest(server=server):
                status, body = self.call(server, "admin", "PATCH",
                                         f"/api/v1/admin/users/{me}",
                                         body={"is_admin": False})
                self.assertEqual(status, 409)
                self.assertEqual(body["error"]["code"], "last_admin")
        self.assertTrue(self.storage.auth_get_user_by_id(me)["is_admin"])

    def test_admin_can_step_down_when_another_admin_exists(self):
        make_user(self.storage, "second-admin@matrix.org", plan="label", is_admin=True)
        me = self.users["admin"]["user_id"]
        status, _ = self.call("fastapi", "admin", "PATCH",
                              f"/api/v1/admin/users/{me}", body={"is_admin": False})
        self.assertEqual(status, 200)

    def test_user_list_is_searchable_and_paginated(self):
        status, body = self.call("stdlib", "admin", "GET", "/api/v1/admin/users",
                                 params={"q": "pro@", "limit": "1"})
        self.assertEqual(status, 200)
        data = body["data"]
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["users"][0]["email"], "pro@matrix.org")
        self.assertIn("admin_count", data)

    def test_invalid_user_changes_are_refused(self):
        uid = self.users["pro"]["user_id"]
        for payload in ({"plan": "gold"}, {"is_admin": "yes"},
                        {"station_limit": -1}, {}):
            with self.subTest(payload=payload):
                status, _ = self.call("fastapi", "admin", "PATCH",
                                      f"/api/v1/admin/users/{uid}", body=payload)
                self.assertEqual(status, 400)
        status, _ = self.call("fastapi", "admin", "PATCH",
                              "/api/v1/admin/users/u_missing", body={"plan": "pro"})
        self.assertEqual(status, 404)


class VaultManager(_Fixture):

    def test_browse_filters_by_tier_and_reports_assignee(self):
        for server in SERVERS:
            with self.subTest(server=server):
                status, body = self.call(server, "admin", "GET", "/api/v1/admin/vault",
                                         params={"category": "djs",
                                                 "assignment": "assigned"})
                self.assertEqual(status, 200, body)
                data = body["data"]
                self.assertEqual(data["total"], 2)
                emails = {r["assigned_user_email"] for r in data["records"]}
                self.assertEqual(emails, {"starter@matrix.org", "pro@matrix.org"})
                self.assertEqual(data["tier_counts"]["assigned"], 2)
                status, body = self.call(server, "admin", "GET", "/api/v1/admin/vault",
                                         params={"category": "djs", "tier": "pro_pool"})
                self.assertEqual([r["record_id"] for r in body["data"]["records"]],
                                 [self.dj["pro"]])

    def test_bulk_release_is_audited_and_visible_immediately(self):
        path = f"/api/v1/djs/{self.dj['vault']}"
        self.assertEqual(self.call("fastapi", "starter", "GET", path)[0], 404)
        status, body = self.call("stdlib", "admin", "POST", "/api/v1/admin/vault/release",
                                 body={"category": "djs", "target_ids": [self.dj["vault"]],
                                       "visibility_tier": "free_pool"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.call("fastapi", "starter", "GET", path)[0], 200)
        entry = self.storage.list_admin_audit(action="vault.release")[0][0]
        self.assertEqual(entry["before_state"][self.dj["vault"]]["visibility_tier"], "vault_only")
        self.assertEqual(entry["after_state"]["records"][self.dj["vault"]]["visibility_tier"], "free_pool")

    def test_unknown_records_are_refused_without_writing(self):
        status, body = self.call("fastapi", "admin", "POST", "/api/v1/admin/vault/release",
                                 body={"category": "djs",
                                       "target_ids": [self.dj["vault"], "dj_ffffffff"],
                                       "visibility_tier": "free_pool"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["details"], ["dj_ffffffff"])
        self.assertEqual(self.storage.record_visibility("djs", self.dj["vault"])[0], "vault_only")

    def test_starter_pool_cap_needs_explicit_force(self):
        with mock.patch("backend.admin_ops.STARTER_POOL_CAP", 1):
            payload = {"category": "stations", "target_ids": [self.station["vault"]],
                       "visibility_tier": "free_pool"}
            for server in SERVERS:
                with self.subTest(server=server):
                    status, body = self.call(server, "admin", "POST",
                                             "/api/v1/admin/vault/release", body=payload)
                    self.assertEqual(status, 409)
                    self.assertEqual(body["error"]["code"], "starter_cap_exceeded")
            # Demotions are never blocked by the cap.
            status, _ = self.call("fastapi", "admin", "POST", "/api/v1/admin/vault/release",
                                  body={**payload, "target_ids": [self.station["free"]],
                                        "visibility_tier": "vault_only"})
            self.assertEqual(status, 200)
            status, _ = self.call("fastapi", "admin", "POST", "/api/v1/admin/vault/release",
                                  body={**payload, "force": True})
            self.assertEqual(status, 200)

    def test_assignment_can_be_cleared(self):
        status, _ = self.call("fastapi", "admin", "POST", "/api/v1/admin/vault/release",
                              body={"category": "industry_targets",
                                    "target_ids": [self.target["mine"]],
                                    "assigned_user_id": ""})
        self.assertEqual(status, 200)
        self.assertIsNone(self.storage.record_visibility(
            "industry_targets", self.target["mine"])[1])


class DiscoveryRequests(_Fixture):

    def test_starter_must_upgrade_for_custom_discovery(self):
        for server in SERVERS:
            with self.subTest(server=server):
                status, body = self.call(server, "starter", "POST",
                                         "/api/v1/discovery-requests",
                                         body={"category": "music_blog"})
                self.assertEqual(status, 403)
                self.assertEqual(body["error"]["code"], "plan_upgrade_required")

    def test_category_must_be_supported(self):
        status, _ = self.call("fastapi", "pro", "POST", "/api/v1/discovery-requests",
                              body={"category": "anything goes"})
        self.assertEqual(status, 400)

    def test_monthly_quota_cannot_be_bypassed(self):
        with mock.patch.dict(os.environ, {"MIE_REQUEST_QUOTA_PRO": "2"}):
            for _ in range(2):
                status, _ = self.call("stdlib", "pro", "POST", "/api/v1/discovery-requests",
                                      body={"category": "playlist_curator"})
                self.assertEqual(status, 201)
            status, body = self.call("fastapi", "pro", "POST", "/api/v1/discovery-requests",
                                     body={"category": "playlist_curator"})
            self.assertEqual(status, 429)
            self.assertEqual(body["error"]["code"], "request_quota_reached")

    def test_requester_sees_only_own_requests_with_team_notes(self):
        status, body = self.call("fastapi", "pro", "POST", "/api/v1/discovery-requests",
                                 body={"category": "music_blog", "genre": "rock"})
        request_id = body["data"]["request_id"]
        self.call("fastapi", "label", "POST", "/api/v1/discovery-requests",
                  body={"category": "festival_event"})
        status, _ = self.call("stdlib", "admin", "PATCH",
                              f"/api/v1/discovery-requests/{request_id}",
                              body={"status": "approved", "admin_notes": "On it"})
        self.assertEqual(status, 200)
        _s, mine = self.call("fastapi", "pro", "GET", "/api/v1/discovery-requests")
        rows = mine["data"]["requests"]
        self.assertEqual([r["request_id"] for r in rows], [request_id])
        self.assertEqual(rows[0]["admin_notes"], "On it")
        _s, everything = self.call("fastapi", "admin", "GET", "/api/v1/discovery-requests")
        self.assertEqual(len(everything["data"]["requests"]), 2)
        self.assertEqual(self.storage.list_admin_audit(action="request.update")[1], 1)

    def test_fulfil_assigns_records_exclusively_to_requester(self):
        _s, body = self.call("fastapi", "pro", "POST", "/api/v1/discovery-requests",
                             body={"category": "music_blog"})
        request_id = body["data"]["request_id"]
        target = self.target["vault"]
        for server in SERVERS:
            path = f"/api/v1/discovery-requests/{request_id}/fulfil"
            status, body = self.call(server, "admin", "POST", path,
                                     body={"target_ids": [target],
                                           "admin_notes": "3 verified blogs"})
            if server == "fastapi":
                self.assertEqual(status, 200, body)
                self.assertEqual(body["data"]["category"], "industry_targets")
            else:
                self.assertEqual(status, 409)  # already fulfilled
        detail = f"/api/v1/industry-targets/{target}"
        self.assertEqual(self.call("fastapi", "pro", "GET", detail)[0], 200)
        self.assertEqual(self.call("fastapi", "label", "GET", detail)[0], 404)
        self.assertEqual(self.storage.get_discovery_request(request_id)["status"], "fulfilled")
        self.assertEqual(self.storage.list_admin_audit(action="request.fulfil")[1], 1)

    def test_fulfil_refuses_records_assigned_to_someone_else(self):
        _s, body = self.call("fastapi", "label", "POST", "/api/v1/discovery-requests",
                             body={"category": "dj"})
        status, body = self.call("fastapi", "admin", "POST",
                                 f"/api/v1/discovery-requests/{body['data']['request_id']}/fulfil",
                                 body={"target_ids": [self.dj["mine"]]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "records_assigned_elsewhere")


class DiscoveryLauncher(_Fixture):

    def test_admin_session_launch_uses_scheduler_and_is_audited(self):
        submitted = []
        app = create_app(self.storage)
        # Swap the app's scheduler submit for a recorder: no provider runs.
        with mock.patch("discovery.async_discovery.DiscoveryJobScheduler.submit",
                        lambda _self, *args: submitted.append(args)):
            client = TestClient(app, raise_server_exceptions=False)
            response = client.post("/api/v1/admin/discovery/jobs",
                                   headers=self.headers["admin"],
                                   json={"organization_type": "music_blog",
                                         "query": "indie rock blogs",
                                         "genre": "rock", "country": "US"})
        self.assertEqual(response.status_code, 202, response.json())
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0][1], "music_blog")
        entry = self.storage.list_admin_audit(action="discovery.launch")[0][0]
        self.assertEqual(entry["actor_email"], "admin@matrix.org")
        self.assertIn("spend", response.json()["data"])

    def test_non_admins_never_reach_the_scheduler(self):
        with mock.patch("discovery.async_discovery.DiscoveryJobScheduler.submit",
                        side_effect=AssertionError("must not submit")):
            client = TestClient(create_app(self.storage), raise_server_exceptions=False)
            for role in ("starter", "pro", "label"):
                with self.subTest(role=role):
                    response = client.post("/api/v1/admin/discovery/jobs",
                                           headers=self.headers[role],
                                           json={"organization_type": "dj"})
                    self.assertEqual(response.status_code, 403)
            for role in ("starter", "pro"):
                status, _ = self.call("stdlib", role, "POST", "/api/v1/admin/discovery/jobs",
                                      body={"organization_type": "dj"})
                self.assertEqual(status, 403)

    def test_spend_cap_refusal_is_429_and_audited(self):
        from discovery.spend import SpendCapExceeded
        with mock.patch("discovery.async_discovery.DiscoveryJobScheduler.submit",
                        side_effect=SpendCapExceeded("budget spent")):
            client = TestClient(create_app(self.storage), raise_server_exceptions=False)
            response = client.post("/api/v1/admin/discovery/jobs",
                                   headers=self.headers["admin"],
                                   json={"organization_type": "dj", "query": "house DJs"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.storage.list_admin_audit(action="discovery.refused")[1], 1)

    def test_stdlib_without_worker_reports_503(self):
        status, body = self.call("stdlib", "admin", "POST", "/api/v1/admin/discovery/jobs",
                                 body={"organization_type": "dj"})
        self.assertEqual(status, 503)
        self.assertEqual(body["error"]["code"], "discovery_scheduler_unavailable")

    def test_missing_query_is_a_400_not_a_500(self):
        with mock.patch("discovery.async_discovery.DiscoveryJobScheduler.submit",
                        side_effect=AssertionError("must not submit")):
            client = TestClient(create_app(self.storage), raise_server_exceptions=False)
            response = client.post("/api/v1/admin/discovery/jobs",
                                   headers=self.headers["admin"],
                                   json={"organization_type": "dj"})
        self.assertEqual(response.status_code, 400)

    def test_job_list_reports_spend_budget(self):
        status, body = self.call("fastapi", "admin", "GET", "/api/v1/admin/discovery/jobs")
        self.assertEqual(status, 200)
        spend = body["data"]["spend"]
        self.assertEqual(spend["remaining"], spend["daily_budget"] - spend["used"])


class PlanReportAndCaps(_Fixture):

    def test_plan_report_reflects_the_real_plan(self):
        for server in SERVERS:
            with self.subTest(server=server):
                status, body = self.call(server, "starter", "GET", "/api/v1/plan")
                self.assertEqual(status, 200)
                data = body["data"]
                self.assertEqual(data["plan"]["id"], "free")
                self.assertEqual(data["plan"]["name"], "Starter")
                self.assertFalse(data["plan"]["billing_configured"])
                # free (unassigned) + mine (assigned to starter)
                self.assertEqual(data["usage"]["djs"]["available"], 2)
                self.assertEqual(data["usage"]["djs"]["assigned_to_you"], 1)
                self.assertFalse(data["discovery_requests"]["allowed"])
                self.assertEqual([p["id"] for p in data["catalog"]],
                                 ["free", "pro", "label"])

    def test_cap_is_cumulative_across_pages(self):
        uid = self.users["pro"]["user_id"]
        self.storage.vault_update_user(uid, {"dj_limit": 2})
        for server in SERVERS:
            with self.subTest(server=server):
                status, body = self.call(server, "pro", "GET", "/api/v1/djs",
                                         params={"limit": "1", "offset": "0"})
                self.assertEqual(body["data"]["total"], 2)
                self.assertTrue(body["data"]["plan_cap_reached"])
                _s, body = self.call(server, "pro", "GET", "/api/v1/djs",
                                     params={"limit": "1", "offset": "2"})
                self.assertEqual(body["data"]["djs"], [])


class IndustryTargetFilters(_Fixture):

    def test_search_and_contact_filters_apply_on_both_servers(self):
        for server in SERVERS:
            with self.subTest(server=server):
                _s, body = self.call(server, "admin", "GET", "/api/v1/industry-targets",
                                     params={"q": "blog vault"})
                self.assertEqual([t["target_id"] for t in body["data"]["industry_targets"]],
                                 [self.target["vault"]])
                _s, body = self.call(server, "admin", "GET", "/api/v1/industry-targets",
                                     params={"has_contact": "false"})
                self.assertEqual(body["data"]["total"], 0)
                _s, body = self.call(server, "admin", "GET", "/api/v1/industry-targets",
                                     params={"genre": "rock", "has_contact": "true"})
                self.assertEqual(body["data"]["total"], 5)

    def test_target_delete_is_admin_only_and_audited(self):
        path = f"/api/v1/industry-targets/{self.target['vault']}"
        self.assertEqual(self.call("fastapi", "label", "DELETE", path)[0], 403)
        self.assertEqual(self.call("fastapi", "admin", "DELETE", path)[0], 200)
        entry = self.storage.list_admin_audit(action="record.delete")[0][0]
        self.assertEqual(entry["target_type"], "industry_targets")
        self.assertEqual(entry["before_state"]["name"], "Blog vault")


class AdminBootstrap(unittest.TestCase):

    def test_env_list_replaces_default_and_grants_on_signup(self):
        import tempfile
        from database.service import PersistenceService
        from auth.service import AuthService
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {"MIE_ADMIN_EMAILS": "Boss@Example.com, ops@example.com"}):
            storage = PersistenceService(os.path.join(tmp, "boot.sqlite"))
            try:
                auth = AuthService(storage)
                boss = auth.create_user("boss@example.com")
                fan = auth.create_user("fan@example.com")
                row = storage.auth_get_user_by_id(boss["user_id"])
                self.assertTrue(row["is_admin"])
                self.assertEqual(row["plan"], "label")
                self.assertFalse(storage.auth_get_user_by_id(fan["user_id"])["is_admin"])
                legacy = auth.create_user("mastermindscreativehq@gmail.com")
                self.assertFalse(storage.auth_get_user_by_id(legacy["user_id"])["is_admin"])
            finally:
                storage.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
