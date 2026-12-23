"""Write and spend endpoints fail closed (Discovery Data Audit, D1).

Covers both the framework-free dispatcher (stdlib server) and the FastAPI app:

- POST /api/v1/ingest, POST /api/v1/djs         -> automation token
- POST /api/v1/djs/discover                     -> automation token (SerpAPI spend)
- DELETE /api/v1/djs/{id}                       -> signed-in operator session
- POST /api/v1/stations/{key}/submission/checks -> signed-in operator session
- GET /api/v1/discovery/audit                   -> automation token (read-only)

Each refused request is checked for the thing that matters: no provider is
selected, no discovery or link fetch is made, no socket is opened, and no row
is written. Positive cases prove the same routes still work with credentials.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from auth.service import AuthService
# Import before any test patches the provider selector: discovery.djs.jobs
# binds select_djs_discovery_provider by name at import time, and the route
# imports it lazily. A first import under the patch below would keep the mock
# bound for every later test in the same process (seen as a DJ job that makes
# no search requests at all in tests that run afterwards).
import discovery.djs.jobs  # noqa: F401
from backend.routes import dispatch
from database.service import PersistenceService
from djs import service as dj_service
from tests._db_safety import TEST_BUDGET_DEFAULTS

TOKEN = "AUTO-TEST-TOKEN-7f3a9c"
SERP_KEY = "SERP-TEST-KEY-NOT-REAL-42"
AUTO = {"Authorization": f"Bearer {TOKEN}"}
ENV = {
    "MIE_AUTOMATION_TOKEN": TOKEN,
    "SERPAPI_API_KEY": SERP_KEY,
    "DJS_SEARCH_BASE_URL": "https://search.example.invalid",
    # clear=True wipes the harness budget; the SerpAPI allowance fails closed
    # without one, so the positive cases state it explicitly.
    **TEST_BUDGET_DEFAULTS,
}
STATION_KEY = "domain:audit-radio.org"
RECORD = {
    "identity_key": STATION_KEY,
    "name": "Audit Radio",
    "organization_type": "radio_station",
    "website": "https://audit-radio.org/",
    "status": "enriched",
}


def _body(payload) -> bytes:
    return json.dumps(payload).encode("utf-8")


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "mie.db"))
        self._patches = [
            mock.patch.dict(os.environ, ENV, clear=True),
            # Any outbound connection attempt is a test failure.
            mock.patch("socket.create_connection",
                       side_effect=AssertionError("network attempted")),
        ]
        for patch in self._patches:
            patch.start()
        # Provider selection is observed, and the provider is a fake.
        self.provider = mock.Mock()
        self.provider.configured = True
        self.provider.search.return_value = []
        self.select = mock.patch(
            "discovery.djs.selector.select_djs_discovery_provider",
            return_value=self.provider).start()
        self._patches.append(mock.patch.stopall)
        self.discover_fetcher = mock.Mock(
            side_effect=AssertionError("discovery fetch attempted"))
        self.link_fetcher = mock.Mock(
            side_effect=AssertionError("link fetch attempted"))
        self.run_link_checks = mock.patch(
            "submissions.service.run_link_checks",
            side_effect=AssertionError("link checks executed")).start()

    def tearDown(self):
        mock.patch.stopall()
        self.repo.close()
        self._tmp.cleanup()

    def _session_headers(self, *, admin: bool = False) -> dict:
        # A Starter session by default; ``admin=True`` for the admin-only
        # actions (shared-record deletes) and unrestricted directory reads.
        svc = AuthService(self.repo)
        email = ("admin@audit.example.org" if admin
                 else "operator@audit.example.org")
        user = svc.create_user(email, "Operator")
        if admin:
            self.repo.vault_update_user(user["user_id"],
                                        {"is_admin": True, "plan": "label"})
        session = svc.create_session(user["user_id"])
        return {"Authorization": f"Bearer {session['session_token']}"}

    def _count(self, table: str) -> int:
        return int(self.repo._conn.execute(
            f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

    def _seed_dj(self) -> str:
        dj = dj_service.create_dj(self.repo, payload={
            "name": "Audit DJ", "platform": "Mixcloud",
            "verification": {"classification": {"verdict": "qualified"}},
        })
        return dj["dj_id"]

    def _assert_no_discovery_side_effects(self):
        self.select.assert_not_called()
        self.provider.search.assert_not_called()
        self.discover_fetcher.assert_not_called()
        self.link_fetcher.assert_not_called()
        self.run_link_checks.assert_not_called()


class StdlibIngestTests(_Base):
    def test_ingest_without_token_writes_nothing(self):
        status, body = dispatch(
            self.repo, "POST", "/api/v1/ingest", {},
            _body({"records": [RECORD]}), headers={})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")
        self.assertEqual(self._count("stations"), 0)

    def test_ingest_with_wrong_token_writes_nothing(self):
        status, _ = dispatch(
            self.repo, "POST", "/api/v1/ingest", {},
            _body({"records": [RECORD]}),
            headers={"Authorization": "Bearer not-the-token"})
        self.assertEqual(status, 401)
        self.assertEqual(self._count("stations"), 0)

    def test_ingest_with_token_is_accepted(self):
        status, _ = dispatch(
            self.repo, "POST", "/api/v1/ingest", {},
            _body({"records": [RECORD], "source": "test"}), headers=AUTO)
        self.assertEqual(status, 200)
        self.assertEqual(self._count("stations"), 1)


class StdlibDiscoverTests(_Base):
    def test_discover_without_token_never_reaches_provider(self):
        status, body = dispatch(
            self.repo, "POST", "/api/v1/djs/discover", {},
            _body({"query": "independent DJ", "limit": 5}), headers={},
            discover_fetcher=self.discover_fetcher)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")
        self._assert_no_discovery_side_effects()

    def test_discover_with_session_token_is_refused(self):
        # A signed-in operator session is NOT an automation credential.
        status, _ = dispatch(
            self.repo, "POST", "/api/v1/djs/discover", {},
            _body({"query": "independent DJ", "limit": 5}),
            headers=self._session_headers(),
            discover_fetcher=self.discover_fetcher)
        self.assertEqual(status, 401)
        self._assert_no_discovery_side_effects()

    def test_discover_with_token_reaches_provider(self):
        status, _ = dispatch(
            self.repo, "POST", "/api/v1/djs/discover", {},
            _body({"query": "independent DJ", "limit": 5}), headers=AUTO,
            discover_fetcher=self.discover_fetcher)
        self.assertNotEqual(status, 401)
        self.select.assert_called_once()
        self.provider.search.assert_called_once()


class StdlibDjWriteTests(_Base):
    def test_create_dj_without_token_writes_nothing(self):
        status, _ = dispatch(
            self.repo, "POST", "/api/v1/djs", {},
            _body({"name": "Unauthorised DJ"}), headers={})
        self.assertEqual(status, 401)
        self.assertEqual(self._count("djs"), 0)

    def test_create_dj_with_token_is_accepted(self):
        status, _ = dispatch(
            self.repo, "POST", "/api/v1/djs", {},
            _body({"name": "Authorised DJ"}), headers=AUTO)
        self.assertEqual(status, 201)
        self.assertEqual(self._count("djs"), 1)

    def test_delete_dj_without_session_keeps_record(self):
        dj_id = self._seed_dj()
        status, body = dispatch(
            self.repo, "DELETE", f"/api/v1/djs/{dj_id}", {}, headers={})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")
        self.assertIsNotNone(dj_service.dj_detail(self.repo, dj_id))

    def test_delete_dj_with_automation_token_is_refused(self):
        # Removing a DJ is an operator action, not an automation one.
        dj_id = self._seed_dj()
        status, _ = dispatch(
            self.repo, "DELETE", f"/api/v1/djs/{dj_id}", {}, headers=AUTO)
        self.assertEqual(status, 401)
        self.assertIsNotNone(dj_service.dj_detail(self.repo, dj_id))

    def test_delete_dj_with_non_admin_session_is_forbidden(self):
        # Phase 0 (audit H1): DJ records are shared data; a signed-in
        # non-admin can no longer delete them.
        dj_id = self._seed_dj()
        status, body = dispatch(
            self.repo, "DELETE", f"/api/v1/djs/{dj_id}", {},
            headers=self._session_headers())
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "forbidden")
        self.assertIsNotNone(dj_service.dj_detail(self.repo, dj_id))

    def test_delete_dj_with_admin_session_succeeds(self):
        dj_id = self._seed_dj()
        status, _ = dispatch(
            self.repo, "DELETE", f"/api/v1/djs/{dj_id}", {},
            headers=self._session_headers(admin=True))
        self.assertEqual(status, 200)
        self.assertIsNone(dj_service.dj_detail(self.repo, dj_id))

    def test_get_dj_requires_a_session_and_the_record_in_scope(self):
        # Phase 0 (audit C2): DJ detail is no longer public. A new DJ is
        # vault-only, so a Starter session sees "not found" and only an
        # admin (or a plan whose pool holds it) can read it.
        dj_id = self._seed_dj()
        status, _ = dispatch(self.repo, "GET", f"/api/v1/djs/{dj_id}", {},
                             headers={})
        self.assertEqual(status, 401)
        status, _ = dispatch(self.repo, "GET", f"/api/v1/djs/{dj_id}", {},
                             headers=self._session_headers())
        self.assertEqual(status, 404)
        status, _ = dispatch(self.repo, "GET", f"/api/v1/djs/{dj_id}", {},
                             headers=self._session_headers(admin=True))
        self.assertEqual(status, 200)


class StdlibSubmissionChecksTests(_Base):
    def test_checks_without_session_never_fetch(self):
        status, _ = dispatch(
            self.repo, "POST", f"/api/v1/stations/{STATION_KEY}/submission/checks",
            {}, headers={}, link_fetcher=self.link_fetcher)
        self.assertEqual(status, 401)
        self._assert_no_discovery_side_effects()

    def test_checks_with_automation_token_is_refused(self):
        status, _ = dispatch(
            self.repo, "POST", f"/api/v1/stations/{STATION_KEY}/submission/checks",
            {}, headers=AUTO, link_fetcher=self.link_fetcher)
        self.assertEqual(status, 401)
        self._assert_no_discovery_side_effects()

    def test_checks_with_session_reaches_the_runner(self):
        self.run_link_checks.side_effect = None
        self.run_link_checks.return_value = {"checks": [], "targets": 0,
                                             "reachable": 0}
        self.repo.ingest_intelligence([RECORD], source="test")
        # The station is vault-only: a Starter session may not run checks
        # on it (404, nothing fetched); an admin session may.
        status, _ = dispatch(
            self.repo, "POST", f"/api/v1/stations/{STATION_KEY}/submission/checks",
            {}, headers=self._session_headers(),
            link_fetcher=self.link_fetcher)
        self.assertEqual(status, 404)
        self.run_link_checks.assert_not_called()
        status, _ = dispatch(
            self.repo, "POST", f"/api/v1/stations/{STATION_KEY}/submission/checks",
            {}, headers=self._session_headers(admin=True),
            link_fetcher=self.link_fetcher)
        self.assertEqual(status, 200)
        self.run_link_checks.assert_called_once()


class StdlibDiscoveryAuditTests(_Base):
    def test_audit_without_token_is_refused(self):
        status, body = dispatch(
            self.repo, "GET", "/api/v1/discovery/audit", {}, headers={})
        self.assertEqual(status, 401)
        self.assertNotIn("stations", body.get("data") or {})
        self._assert_no_discovery_side_effects()

    def test_audit_with_session_is_refused(self):
        status, _ = dispatch(
            self.repo, "GET", "/api/v1/discovery/audit", {},
            headers=self._session_headers())
        self.assertEqual(status, 401)

    def test_audit_with_token_is_read_only_and_leaks_no_secret(self):
        self.repo.ingest_intelligence([RECORD], source="test")
        before = {t: self._count(t) for t in ("stations", "djs",
                                              "discovery_jobs", "contacts")}
        status, body = dispatch(
            self.repo, "GET", "/api/v1/discovery/audit", {}, headers=AUTO)
        self.assertEqual(status, 200)
        data = body["data"]
        self.assertTrue(data["read_only"])
        self.assertTrue(data["configuration"]["serpapi_key_configured"])
        self.assertNotIn(SERP_KEY, json.dumps(body))
        self.assertNotIn(TOKEN, json.dumps(body))
        self._assert_no_discovery_side_effects()
        after = {t: self._count(t) for t in before}
        self.assertEqual(before, after)


class FastApiParityTests(_Base):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.app import create_app
        self.client = TestClient(create_app(self.repo),
                                 raise_server_exceptions=False)

    def test_ingest_requires_token(self):
        self.assertEqual(self.client.post(
            "/api/v1/ingest", json={"records": [RECORD]}).status_code, 401)
        self.assertEqual(self._count("stations"), 0)
        self.assertEqual(self.client.post(
            "/api/v1/ingest", json={"records": [RECORD]},
            headers=AUTO).status_code, 200)
        self.assertEqual(self._count("stations"), 1)

    def test_discover_requires_token(self):
        response = self.client.post("/api/v1/djs/discover",
                                    json={"query": "independent DJ"})
        self.assertEqual(response.status_code, 401)
        self._assert_no_discovery_side_effects()

    def test_create_dj_requires_token(self):
        self.assertEqual(self.client.post(
            "/api/v1/djs", json={"name": "Nope"}).status_code, 401)
        self.assertEqual(self._count("djs"), 0)

    def test_delete_dj_requires_session(self):
        dj_id = self._seed_dj()
        self.assertEqual(
            self.client.delete(f"/api/v1/djs/{dj_id}").status_code, 401)
        self.assertEqual(
            self.client.delete(f"/api/v1/djs/{dj_id}",
                               headers=AUTO).status_code, 401)
        self.assertIsNotNone(dj_service.dj_detail(self.repo, dj_id))
        # Phase 0 (audit H1): admin-only.
        self.assertEqual(
            self.client.delete(f"/api/v1/djs/{dj_id}",
                               headers=self._session_headers()).status_code,
            403)
        self.assertIsNotNone(dj_service.dj_detail(self.repo, dj_id))
        self.assertEqual(
            self.client.delete(f"/api/v1/djs/{dj_id}",
                               headers=self._session_headers(admin=True)
                               ).status_code,
            200)

    def test_checks_require_session(self):
        self.repo.ingest_intelligence([RECORD], source="test")
        self.assertEqual(self.client.post(
            f"/api/v1/stations/{STATION_KEY}/submission/checks").status_code,
            401)
        self._assert_no_discovery_side_effects()

    def test_audit_requires_token(self):
        self.assertEqual(
            self.client.get("/api/v1/discovery/audit").status_code, 401)
        response = self.client.get("/api/v1/discovery/audit", headers=AUTO)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["data"]["read_only"])
        self._assert_no_discovery_side_effects()


if __name__ == "__main__":
    unittest.main()
