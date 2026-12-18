"""Automation endpoints (POST and GET /api/v1/discovery/jobs) fail CLOSED.

- With no MIE_AUTOMATION_TOKEN configured every request is refused (401).
- The only unauthenticated mode is an explicit local opt-out
  (MIE_ALLOW_UNAUTHENTICATED_AUTOMATION=1), and it is refused on any hosted
  deployment (Railway markers present), so it can never open production.
- A configured token must match exactly.

Both servers are exercised: the framework-free dispatcher used by the stdlib
server, and the FastAPI app. No test here launches a discovery job: the POST
checks that use a valid token send an invalid organization_type, which is
rejected after authentication and before any job is queued.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from backend import routes
from backend.routes import dispatch
from database.service import PersistenceService

RUN_ID = "job_" + "7" * 24
TOKEN = "MIE-AUTH-TEST-TOKEN"
GOOD = {"Authorization": f"Bearer {TOKEN}"}
HOSTED = {"RAILWAY_ENVIRONMENT_NAME": "production"}
POST_BODY = json.dumps({"organization_type": "venue", "query": "x"}).encode("utf-8")


def _seed_completed_run(repo) -> None:
    repo.record_discovery_job({
        "run_id": RUN_ID, "organization_type": "radio",
        "config": {"organization_type": "radio", "query": "x"},
        "provider": "serpapi_google", "queries_run": 1,
        "candidates_found": 1, "records_ingested": 1, "duplicates": 0,
        "failures": 0, "status": "completed", "error": None,
        "started_at": "2026-01-01T00:00:00Z",
        "completed_at": "2026-01-01T00:00:01Z"})


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "a.db"))
        _seed_completed_run(self.repo)
        # A stub scheduler: if authentication ever regressed, a job would be
        # recorded here instead of running a live discovery pipeline.
        self.scheduler = mock.Mock()

    def tearDown(self):
        self.repo.close()
        self._tmp.cleanup()

    def _env(self, env):
        return mock.patch.dict(os.environ, env, clear=True)

    def _post(self, headers):
        return dispatch(self.repo, "POST", "/api/v1/discovery/jobs", {},
                        POST_BODY, headers=headers,
                        discovery_scheduler=self.scheduler)

    def _get(self, headers):
        return dispatch(self.repo, "GET", f"/api/v1/discovery/jobs/{RUN_ID}",
                        {}, headers=headers)

    def _job_rows(self) -> int:
        return int(self.repo._conn.execute(
            "SELECT COUNT(*) AS n FROM discovery_jobs").fetchone()["n"])


class HostedFailsClosedTests(_Base):
    def test_hosted_without_token_refuses_submit_and_status(self):
        with self._env(HOSTED):
            post_status, post_body = self._post({})
            get_status, get_body = self._get({})
        self.assertEqual(post_status, 401)
        self.assertEqual(post_body["error"]["code"], "unauthorized")
        self.assertEqual(get_status, 401)
        self.assertIsNone(get_body["data"])
        self.assertNotIn(RUN_ID, json.dumps(get_body))
        self.scheduler.submit.assert_not_called()

    def test_hosted_opt_out_is_refused(self):
        env = dict(HOSTED, MIE_ALLOW_UNAUTHENTICATED_AUTOMATION="1")
        with self._env(env):
            self.assertEqual(self._post({})[0], 401)
            self.assertEqual(self._get({})[0], 401)

    def test_hosted_wrong_token_is_refused(self):
        env = dict(HOSTED, MIE_AUTOMATION_TOKEN=TOKEN)
        with self._env(env):
            bad = {"Authorization": "Bearer not-the-token"}
            self.assertEqual(self._post(bad)[0], 401)
            self.assertEqual(self._get(bad)[0], 401)
            self.assertEqual(self._get({"Authorization": TOKEN})[0], 401)
        self.scheduler.submit.assert_not_called()

    def test_hosted_correct_token_is_accepted(self):
        env = dict(HOSTED, MIE_AUTOMATION_TOKEN=TOKEN)
        with self._env(env):
            status, body = self._get(GOOD)
            self.assertEqual(status, 200)
            self.assertEqual(body["data"]["run_id"], RUN_ID)
            # Authenticated, then rejected by validation: no job is queued.
            self.assertEqual(self._post(GOOD)[0], 400)
        self.scheduler.submit.assert_not_called()
        self.assertEqual(self._job_rows(), 1)


class LocalDevelopmentTests(_Base):
    def test_local_without_token_or_opt_out_is_refused(self):
        with self._env({}):
            self.assertEqual(self._post({})[0], 401)
            self.assertEqual(self._get({})[0], 401)

    def test_local_explicit_opt_out_allows_status_read(self):
        with self._env({"MIE_ALLOW_UNAUTHENTICATED_AUTOMATION": "1"}):
            status, body = self._get({})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["run_id"], RUN_ID)

    def test_local_opt_out_requires_an_affirmative_value(self):
        for value in ("0", "", "no", "off"):
            with self.subTest(value=value), \
                    self._env({"MIE_ALLOW_UNAUTHENTICATED_AUTOMATION": value}):
                self.assertEqual(self._get({})[0], 401)

    def test_configured_token_is_enforced_even_with_local_opt_out(self):
        env = {"MIE_AUTOMATION_TOKEN": TOKEN,
               "MIE_ALLOW_UNAUTHENTICATED_AUTOMATION": "1"}
        with self._env(env):
            self.assertEqual(self._get({})[0], 401)
            self.assertEqual(self._get(GOOD)[0], 200)


class GateFunctionTests(unittest.TestCase):
    def test_bearer_scheme_is_case_insensitive_and_exact(self):
        with mock.patch.dict(os.environ, {"MIE_AUTOMATION_TOKEN": TOKEN},
                             clear=True):
            self.assertTrue(routes.automation_auth_ok(f"bearer {TOKEN}"))
            self.assertFalse(routes.automation_auth_ok(f"Basic {TOKEN}"))
            self.assertFalse(routes.automation_auth_ok("Bearer "))
            self.assertFalse(routes.automation_auth_ok(None))
            self.assertFalse(routes.automation_auth_ok(f"Bearer {TOKEN}x"))

    def test_whitespace_only_token_counts_as_unset(self):
        with mock.patch.dict(os.environ, {"MIE_AUTOMATION_TOKEN": "   "},
                             clear=True):
            self.assertFalse(routes.automation_auth_ok(f"Bearer {TOKEN}"))


class FastApiAutomationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "f.db"))
        _seed_completed_run(self.repo)
        from fastapi.testclient import TestClient
        from backend.app import create_app
        self.client = TestClient(create_app(self.repo), raise_server_exceptions=False)

    def tearDown(self):
        self.repo.close()
        self._tmp.cleanup()

    def test_hosted_fastapi_refuses_submit_and_status_without_token(self):
        with mock.patch.dict(os.environ, HOSTED, clear=True):
            post = self.client.post("/api/v1/discovery/jobs", json={"organization_type": "venue"})
            get = self.client.get(f"/api/v1/discovery/jobs/{RUN_ID}")
        self.assertEqual(post.status_code, 401)
        self.assertEqual(get.status_code, 401)
        self.assertNotIn(RUN_ID, get.text)

    def test_hosted_fastapi_opt_out_is_refused(self):
        env = dict(HOSTED, MIE_ALLOW_UNAUTHENTICATED_AUTOMATION="1")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(self.client.get(f"/api/v1/discovery/jobs/{RUN_ID}").status_code, 401)

    def test_fastapi_correct_token_reads_status_and_wrong_token_is_refused(self):
        env = dict(HOSTED, MIE_AUTOMATION_TOKEN=TOKEN)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(self.client.get(
                f"/api/v1/discovery/jobs/{RUN_ID}",
                headers={"Authorization": "Bearer wrong"}).status_code, 401)
            ok = self.client.get(f"/api/v1/discovery/jobs/{RUN_ID}", headers=GOOD)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["data"]["run_id"], RUN_ID)

    def test_local_fastapi_opt_out_allows_status_read(self):
        with mock.patch.dict(os.environ, {"MIE_ALLOW_UNAUTHENTICATED_AUTOMATION": "1"}, clear=True):
            self.assertEqual(self.client.get(f"/api/v1/discovery/jobs/{RUN_ID}").status_code, 200)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
