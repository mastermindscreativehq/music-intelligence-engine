"""Phase 0 permission matrix: who may read which directory record.

Covers five roles (signed out, Starter, Pro, Label, Admin) on every station,
DJ and industry-target data endpoint, on BOTH servers: the FastAPI app that
production runs (``backend.app``) and the stdlib dispatcher
(``backend.routes``) behind the reference server and webapp.

Regressions pinned here (audit "MIE product audit and roadmap"):

* C1  list endpoints returned vault-only records to signed-out callers.
* C2  detail / intelligence / contacts / verification / submission and DJ
      detail never checked visibility.
* C3  the stdlib ``GET /admin/users`` and ``PATCH /discovery-requests/{id}``
      let signed-out callers through.
* H1  any signed-in user could delete a shared DJ record.
* Assigned records are visible only to their assignee and admins.
* Outreach to an industry target could resolve a vault target's contact.
* Opportunities ranked stations outside the caller's pool.

``RouteDecisionCoverage`` fails when a route is added to either server without
an entitlement decision recorded in ``DECISIONS``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from auth import entitlements as ent
from backend.app import create_app
from backend.routes import ROUTE_TABLE, dispatch
from database.service import PersistenceService
from djs import service as dj_service
from tests.entitlement_helpers import make_user
from tests.test_phase6_database_api import kzow
from tests.test_phase8_submissions import _identity_key

ROLES = ("anonymous", "starter", "pro", "label", "admin")
SERVERS = ("fastapi", "stdlib")

# Every route on either server and its entitlement decision.
#   public     no session needed, exposes no directory data
#   session    signed-in caller, scoped to their own data
#   admin      signed-in admin only (401 signed out, 403 otherwise)
#   automation MIE_AUTOMATION_TOKEN bearer only
#   operator   MIE_OPERATOR_TOKEN bearer only
#   list       entitlement-scoped directory list (teaser when signed out)
#   record     entitlement-scoped single directory record
DECISIONS = {
    ("GET", "/api/v1/health"): "public",
    ("GET", "/api/v1/openapi.json"): "public",
    ("GET", "/api/v1/docs"): "public",
    ("GET", "/api/v1/plan"): "public",
    ("GET", "/api/v1/runs/{run_id}"): "public",
    ("POST", "/api/v1/auth/handoff"): "public",
    ("POST", "/api/v1/auth/logout"): "public",
    ("GET", "/api/v1/auth/google/start"): "public",
    ("GET", "/api/v1/auth/google/callback"): "public",
    ("GET", "/api/v1/auth/me"): "session",
    ("GET", "/api/v1/auth/google/connect"): "session",
    ("POST", "/api/v1/auth/google/disconnect"): "session",
    ("PATCH", "/api/v1/auth/profile"): "session",
    ("GET", "/api/v1/email-providers"): "session",
    ("POST", "/api/v1/tracks"): "session",
    ("POST", "/api/v1/tracks/releases"): "session",
    ("GET", "/api/v1/tracks"): "session",
    ("GET", "/api/v1/tracks/{track_id}"): "session",
    ("DELETE", "/api/v1/tracks/{track_id}"): "session",
    ("PATCH", "/api/v1/tracks/{track_id}"): "session",
    ("POST", "/api/v1/outreach"): "session",
    ("GET", "/api/v1/outreach"): "session",
    ("POST", "/api/v1/outreach/draft-email"): "session",
    ("POST", "/api/v1/outreach/{outreach_id}/event"): "session",
    ("POST", "/api/v1/outreach/{outreach_id}/send"): "session",
    ("GET", "/api/v1/outreach/{outreach_id}"): "session",
    ("DELETE", "/api/v1/outreach/{outreach_id}"): "session",
    ("GET", "/api/v1/opportunities"): "session",
    ("POST", "/api/v1/discovery-requests"): "session",
    ("GET", "/api/v1/discovery-requests"): "session",
    ("PATCH", "/api/v1/discovery-requests/{request_id}"): "admin",
    ("GET", "/api/v1/admin/users"): "admin",
    ("PATCH", "/api/v1/admin/users/{user_id}"): "admin",
    ("POST", "/api/v1/admin/vault/release"): "admin",
    ("POST", "/api/v1/discovery-requests/{request_id}/fulfil"): "admin",
    ("GET", "/api/v1/admin/vault"): "admin",
    ("GET", "/api/v1/admin/audit"): "admin",
    ("POST", "/api/v1/admin/discovery/jobs"): "admin",
    ("GET", "/api/v1/admin/discovery/jobs"): "admin",
    ("GET", "/api/v1/admin/discovery/jobs/{run_id}"): "admin",
    ("GET", "/api/v1/admin/discovery/reservations"): "admin",
    ("POST", "/api/v1/admin/discovery/reservations/{run_id}/settle"): "admin",
    # Radio Station Intelligence v2.
    ("GET", "/api/v1/admin/serpapi/usage"): "admin",
    ("GET", "/api/v1/admin/serpapi/key-cutovers"): "admin",
    ("POST", "/api/v1/admin/serpapi/key-cutovers"): "admin",
    ("GET", "/api/v1/admin/stations/queue"): "admin",
    ("GET", "/api/v1/admin/stations/{key}/assessment"): "admin",
    ("POST", "/api/v1/admin/stations/{key}/reassess"): "admin",
    ("POST", "/api/v1/admin/stations/{key}/reject"): "admin",
    ("POST", "/api/v1/admin/stations/{key}/approve"): "admin",
    ("POST", "/api/v1/discovery/radio/rotation"): "automation",
    ("DELETE", "/api/v1/djs/{dj_id}"): "admin",
    ("DELETE", "/api/v1/industry-targets/{target_id}"): "admin",
    ("POST", "/api/v1/ingest"): "automation",
    ("POST", "/api/v1/djs"): "automation",
    ("POST", "/api/v1/djs/discover"): "automation",
    ("POST", "/api/v1/discovery/jobs"): "automation",
    ("GET", "/api/v1/discovery/jobs/{run_id}"): "automation",
    ("GET", "/api/v1/discovery/audit"): "automation",
    ("PATCH", "/api/v1/stations/{key}/overrides"): "operator",
    ("GET", "/api/v1/stations"): "list",
    ("GET", "/api/v1/djs"): "list",
    ("GET", "/api/v1/industry-targets"): "list",
    ("GET", "/api/v1/stations/{key}"): "record",
    ("GET", "/api/v1/stations/{key}/intelligence"): "record",
    ("GET", "/api/v1/stations/{key}/contacts"): "record",
    ("GET", "/api/v1/stations/{key}/verification"): "record",
    ("GET", "/api/v1/stations/{key}/submission"): "record",
    ("GET", "/api/v1/stations/{key}/submission/checks"): "record",
    ("POST", "/api/v1/stations/{key}/submission/checks"): "record",
    ("GET", "/api/v1/djs/{dj_id}"): "record",
    ("GET", "/api/v1/industry-targets/{target_id}"): "record",
    ("GET", "/api/v1/industry-targets/{target_id}/channels"): "record",
}
# Well-formed (but non-existent) path parameters: the stdlib table constrains
# id shapes, and a malformed id would 404 before any gate runs.
PARAM_SAMPLES = {
    "key": "domain:nowhere-mie.org", "dj_id": "dj_00", "target_id": "tgt_00",
    "track_id": "sha256:" + "0" * 64, "outreach_id": "om_00",
    "run_id": "job_00", "request_id": "req_00", "user_id": "u_00",
}
DIRECTORY_PREFIXES = ("/api/v1/stations", "/api/v1/djs",
                      "/api/v1/industry-targets")
STATION_RECORD_SUFFIXES = ("", "/intelligence", "/contacts", "/verification",
                           "/submission", "/submission/checks")

# Record -> roles that may see it (admin always may).
#   free         free_pool, unassigned
#   pro          pro_pool, unassigned
#   vault        vault_only, unassigned
#   mine         vault_only, assigned to the Starter user
#   pro_assigned free_pool, assigned to the Pro user (assignment is exclusive)
VISIBLE_TO = {
    "free": {"starter", "pro", "label", "admin"},
    "pro": {"pro", "label", "admin"},
    "vault": {"admin"},
    "mine": {"starter", "admin"},
    "pro_assigned": {"pro", "admin"},
}
SLOTS = tuple(VISIBLE_TO)
TEASER_SLOTS = {"free"}          # what a signed-out list may show


def _station_record(slot: str) -> dict:
    record = json.loads(json.dumps(kzow()).replace(
        "www.kzow.example", f"www.{slot.replace('_', '-')}-mie-radio.org"))
    record["station_id"] = f"st-{slot}"
    record["name"] = f"Station {slot}"
    return record


def _dj_payload(slot: str) -> dict:
    host = f"{slot.replace('_', '-')}-mie-djs.org"
    return {
        "name": f"DJ {slot}", "stage_name": f"DJ {slot}", "role": "host",
        "program": "Matrix Hour", "country": "US", "state_or_region": "OR",
        "city": "Portland", "genres": ["rock"], "formats": ["music"],
        "source_urls": [f"https://{host}/dj"],
        "channels": [{"channel": "email", "value": f"dj@{host}",
                      "source_url": f"https://{host}/dj"}],
    }


def _target(slot: str) -> tuple[dict, list]:
    host = f"{slot.replace('_', '-')}-mie-blog.org"
    record = {
        "target_id": "tgt_" + hashlib.sha1(slot.encode()).hexdigest()[:16],
        "category": "music_blog",
        "name": f"Blog {slot}", "country": "US", "genres": ["rock"],
        "formats": [], "source_urls": [f"https://{host}"],
        "verification": {"discovered": True},
        "discovered_at": "2026-01-01T00:00:00+00:00",
        "last_observed_at": "2026-01-01T00:00:00+00:00",
        "last_stored_at": "2026-01-01T00:00:00+00:00",
    }
    channels = [{"channel": "email", "value": f"editor@{host}",
                 "source_url": f"https://{host}/contact"}]
    return record, channels


class _Fixture(unittest.TestCase):
    """One SQLite store with a record per slot in every category."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = PersistenceService(
            os.path.join(self._tmp.name, "matrix.sqlite"))
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.storage.close)
        self.users, self.headers = {}, {"anonymous": None}
        for role, plan, admin in (("starter", "free", False),
                                  ("pro", "pro", False),
                                  ("label", "label", False),
                                  ("admin", "label", True)):
            user, headers = make_user(self.storage, f"{role}@matrix.org",
                                      plan=plan, is_admin=admin)
            self.users[role], self.headers[role] = user, headers

        self.station = {}
        records = [_station_record(slot) for slot in SLOTS]
        self.storage.ingest_intelligence(records, source="tests")
        for slot, record in zip(SLOTS, records):
            self.station[slot] = _identity_key(record)
        self.dj = {slot: dj_service.create_dj(
            self.storage, payload=_dj_payload(slot))["dj_id"] for slot in SLOTS}
        self.target = {}
        for slot in SLOTS:
            record, channels = _target(slot)
            self.storage.save_industry_target(record, channels)
            self.target[slot] = record["target_id"]

        for category, ids in (("stations", self.station), ("djs", self.dj),
                              ("industry_targets", self.target)):
            self.storage.vault_release(category, [ids["free"]], "free_pool")
            self.storage.vault_release(category, [ids["pro"]], "pro_pool")
            self.storage.vault_release(category, [ids["mine"]], "vault_only",
                                       self.users["starter"]["user_id"])
            self.storage.vault_release(category, [ids["pro_assigned"]],
                                       "free_pool", self.users["pro"]["user_id"])
        self.app = create_app(self.storage)
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def call(self, server, role, method, path, params=None, body=None):
        headers = self.headers[role]
        if server == "fastapi":
            response = self.client.request(
                method, path, params=params or {}, headers=headers or {},
                json=body if body is not None else None)
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            return response.status_code, payload
        raw = json.dumps(body).encode() if body is not None else None
        return dispatch(self.storage, method, path,
                        {k: [v] for k, v in (params or {}).items()},
                        raw, headers=headers)


class ListVisibility(_Fixture):
    """C1: every list returns exactly the caller's pool."""

    LISTS = (("/api/v1/stations", "stations", "identity_key", "station"),
             ("/api/v1/djs", "djs", "dj_id", "dj"),
             ("/api/v1/industry-targets", "industry_targets", "target_id",
              "target"))

    def test_lists_return_exactly_the_callers_pool(self):
        for server in SERVERS:
            for path, key, id_field, attr in self.LISTS:
                ids = getattr(self, attr)
                for role in ROLES:
                    with self.subTest(server=server, path=path, role=role):
                        status, env = self.call(server, role, "GET", path,
                                                {"limit": "200"})
                        self.assertEqual(status, 200, env)
                        got = {r[id_field] for r in env["data"][key]}
                        if role == "anonymous":
                            want = {ids[s] for s in TEASER_SLOTS}
                        else:
                            want = {ids[s] for s in SLOTS
                                    if role in VISIBLE_TO[s]}
                        self.assertEqual(got, want)
                        self.assertEqual(env["data"]["total"], len(want))

    def test_signed_out_teaser_carries_no_contact_data(self):
        for server in SERVERS:
            for path, key, _id, _attr in self.LISTS:
                with self.subTest(server=server, path=path):
                    status, env = self.call(server, "anonymous", "GET", path)
                    self.assertEqual(status, 200)
                    data = env["data"]
                    self.assertTrue(data["teaser"])
                    self.assertTrue(data["has_more_in_vault"])
                    self.assertTrue(data[key])
                    for row in data[key]:
                        self.assertTrue(row["teaser"])
                        for field in ent.CONTACT_FIELDS - {"channels"}:
                            self.assertNotIn(field, row)
                        self.assertEqual(row.get("channels", []), [])
                    blob = json.dumps(data)
                    self.assertNotIn("@", blob, "an email leaked")
                    # No contact page, submission route or source page. (A
                    # station id is "domain:<site>", so the public domain
                    # itself is visible by design; it carries no contact.)
                    for marker in ("/contact", "/submit", "https://",
                                   "mie-blog.org", "mie-djs.org"):
                        self.assertNotIn(marker, blob)

    def test_signed_in_lists_keep_quality_filters_and_plan_fields(self):
        # A rejected DJ in the caller's own pool stays hidden: the scoped list
        # is the existing quality-aware query, not a parallel one.
        rejected = dj_service.create_dj(self.storage, payload=dict(
            _dj_payload("rejected"),
            verification={"classification": {"verdict": "rejected"}}))
        self.storage.vault_release("djs", [rejected["dj_id"]], "free_pool")
        for server in SERVERS:
            for role in ("starter", "admin"):
                with self.subTest(server=server, role=role):
                    status, env = self.call(server, role, "GET", "/api/v1/djs")
                    self.assertEqual(status, 200)
                    ids = {r["dj_id"] for r in env["data"]["djs"]}
                    self.assertNotIn(rejected["dj_id"], ids)
                    self.assertGreaterEqual(env["data"]["rejected_excluded"], 1)
                    self.assertIn("plan", env["data"])
                    self.assertIn("visible_limit", env["data"])
                    self.assertNotIn("teaser", env["data"])
        # Admin sees no hidden vault; a Starter does.
        _s, env = self.call("fastapi", "admin", "GET", "/api/v1/stations")
        self.assertFalse(env["data"]["has_more_in_vault"])
        _s, env = self.call("fastapi", "starter", "GET", "/api/v1/stations")
        self.assertTrue(env["data"]["has_more_in_vault"])

    def test_list_filters_apply_inside_the_scope(self):
        for server in SERVERS:
            with self.subTest(server=server):
                status, env = self.call(server, "pro", "GET",
                                        "/api/v1/stations",
                                        {"q": "Station pro"})
                self.assertEqual(status, 200)
                names = {r["name"] for r in env["data"]["stations"]}
                self.assertEqual(names, {"Station pro", "Station pro_assigned"})


class RecordVisibility(_Fixture):
    """C2 and assignment: per-record reads honour the same scope."""

    def _record_paths(self, slot):
        key = self.station[slot]
        paths = [f"/api/v1/stations/{key}{suffix}"
                 for suffix in STATION_RECORD_SUFFIXES]
        paths.append(f"/api/v1/djs/{self.dj[slot]}")
        return paths

    def test_record_reads_follow_the_matrix_on_both_servers(self):
        for server in SERVERS:
            for slot in SLOTS:
                paths = list(self._record_paths(slot))
                if server == "stdlib":   # target detail is stdlib-only
                    paths += [f"/api/v1/industry-targets/{self.target[slot]}",
                              f"/api/v1/industry-targets/{self.target[slot]}"
                              "/channels"]
                for path in paths:
                    for role in ROLES:
                        with self.subTest(server=server, path=path, role=role):
                            status, env = self.call(server, role, "GET", path)
                            if role == "anonymous":
                                self.assertEqual(status, 401, env)
                            elif role in VISIBLE_TO[slot]:
                                self.assertEqual(status, 200, env)
                            else:
                                self.assertEqual(status, 404, env)
                                self.assertNotIn("@", json.dumps(env))

    def test_hidden_record_is_indistinguishable_from_a_missing_one(self):
        for server in SERVERS:
            with self.subTest(server=server):
                hidden = self.call(server, "starter", "GET",
                                   f"/api/v1/stations/{self.station['vault']}")
                missing = self.call(server, "starter", "GET",
                                    "/api/v1/stations/domain:nope.org")
                self.assertEqual(hidden[0], missing[0])
                self.assertEqual(hidden[1]["error"]["code"],
                                 missing[1]["error"]["code"])

    def test_link_checks_cannot_be_run_on_a_hidden_station(self):
        fetcher = mock.Mock(side_effect=AssertionError("must not fetch"))
        app = create_app(self.storage, link_fetcher=fetcher)
        client = TestClient(app, raise_server_exceptions=False)
        path = f"/api/v1/stations/{self.station['vault']}/submission/checks"
        response = client.post(path, headers=self.headers["starter"])
        self.assertEqual(response.status_code, 404)
        status, _ = dispatch(self.storage, "POST", path, {}, None,
                             headers=self.headers["starter"],
                             link_fetcher=fetcher)
        self.assertEqual(status, 404)
        fetcher.assert_not_called()

    def test_entitlement_change_takes_effect_immediately(self):
        path = f"/api/v1/stations/{self.station['vault']}/contacts"
        self.assertEqual(self.call("fastapi", "starter", "GET", path)[0], 404)
        self.storage.vault_release("stations", [self.station["vault"]],
                                   "free_pool")
        self.assertEqual(self.call("fastapi", "starter", "GET", path)[0], 200)
        self.assertEqual(self.call("fastapi", "anonymous", "GET", path)[0], 401)


class DeleteAndAdminRoutes(_Fixture):
    """H1 and C3: shared deletes and admin routes are admin-only."""

    def test_dj_delete_is_admin_only(self):
        for server in SERVERS:
            for role in ROLES:
                with self.subTest(server=server, role=role):
                    dj_id = dj_service.create_dj(
                        self.storage, payload=_dj_payload(
                            f"del-{server}-{role}"))["dj_id"]
                    status, _ = self.call(server, role, "DELETE",
                                          f"/api/v1/djs/{dj_id}")
                    want = {"anonymous": 401, "admin": 200}.get(role, 403)
                    self.assertEqual(status, want)
                    exists = self.storage.get_dj(dj_id) is not None
                    self.assertEqual(exists, role != "admin")

    def test_industry_target_delete_is_admin_only(self):
        for role in ROLES:
            with self.subTest(role=role):
                record, channels = _target(f"del-{role}")
                self.storage.save_industry_target(record, channels)
                status, _ = self.call("stdlib", role, "DELETE",
                                      f"/api/v1/industry-targets/"
                                      f"{record['target_id']}")
                self.assertEqual(status,
                                 {"anonymous": 401, "admin": 200}.get(role, 403))

    def test_admin_routes_reject_everyone_but_admins(self):
        request = self.storage.create_discovery_request(
            self.users["starter"], {"category": "stations"})
        calls = (
            ("GET", "/api/v1/admin/users", None),
            ("PATCH", f"/api/v1/admin/users/{self.users['label']['user_id']}",
             {"plan": "label"}),
            ("POST", "/api/v1/admin/vault/release",
             {"category": "stations", "target_ids": [self.station["free"]],
              "visibility_tier": "free_pool"}),
            ("PATCH", f"/api/v1/discovery-requests/{request['request_id']}",
             {"status": "approved"}),
        )
        for server in SERVERS:
            for method, path, body in calls:
                for role in ROLES:
                    with self.subTest(server=server, path=path, role=role):
                        status, env = self.call(server, role, method, path,
                                                body=body)
                        want = {"anonymous": 401, "admin": 200}.get(role, 403)
                        self.assertEqual(status, want, env)
                        if role != "admin":
                            self.assertNotIn("@matrix.org", json.dumps(env))


class IndirectReads(_Fixture):
    """Paths that read directory data on the caller's behalf."""

    def _outreach(self, slot):
        return {"recipient": {"target_type": "industry_target",
                              "target_id": self.target[slot]},
                "subject": "Hello", "body": "Hi"}

    def test_outreach_cannot_resolve_a_hidden_industry_target(self):
        for server in SERVERS:
            with self.subTest(server=server):
                status, env = self.call(server, "starter", "POST",
                                        "/api/v1/outreach",
                                        body=self._outreach("vault"))
                self.assertEqual(status, 400, env)
                self.assertIn("industry_target_not_found", json.dumps(env))
                self.assertNotIn("vault-mie-blog.org", json.dumps(env))
                status, env = self.call(server, "starter", "POST",
                                        "/api/v1/outreach",
                                        body=self._outreach("free"))
                self.assertEqual(status, 201, env)

    def test_opportunities_only_rank_stations_in_scope(self):
        from opportunity import service as opportunity_service
        from submissions import service as submission_service
        seen = {}

        def capture(storage, track, **kwargs):
            rows, *_ = storage.list_stations(
                limit=500, offset=0, exclude_dev=True,
                exclude_quarantined=True, visibility=kwargs.get("visibility"))
            seen["keys"] = {r["identity_key"] for r in rows}
            return {"opportunities": [], "total": 0}

        track = {"track_id": "t1", "owner_user_id": "x"}
        with mock.patch.object(submission_service, "get_track",
                               return_value=track), \
                mock.patch.object(opportunity_service, "compute_opportunities",
                                  side_effect=capture):
            for server in SERVERS:
                for role in ("starter", "pro", "admin"):
                    with self.subTest(server=server, role=role):
                        status, env = self.call(server, role, "GET",
                                                "/api/v1/opportunities",
                                                {"track_id": "t1"})
                        self.assertEqual(status, 200, env)
                        want = {self.station[s] for s in SLOTS
                                if role in VISIBLE_TO[s]}
                        self.assertEqual(seen["keys"], want)


class EntitlementRules(unittest.TestCase):
    """The pure rules, including fail-closed defaults."""

    def test_roles(self):
        self.assertEqual(ent.role_of(None), "anonymous")
        self.assertEqual(ent.role_of({"plan": "free"}), "starter")
        self.assertEqual(ent.role_of({"plan": "pro"}), "pro")
        self.assertEqual(ent.role_of({"plan": "label"}), "label")
        self.assertEqual(ent.role_of({"plan": "free", "is_admin": 1}), "admin")
        self.assertEqual(ent.role_of({"plan": "enterprise"}), "starter")
        self.assertEqual(ent.role_of({"plan": "pro", "is_admin": "0"}), "pro")

    def test_unknown_or_missing_tier_fails_closed(self):
        scope = ent.scope_for({"user_id": "u1", "plan": "label"})
        self.assertFalse(ent.record_visible(scope, None, None))
        self.assertFalse(ent.record_visible(scope, "mystery", None))
        self.assertTrue(ent.record_visible(scope, "pro_pool", None))
        self.assertFalse(ent.record_visible(scope, "free_pool", "u2"))
        self.assertTrue(ent.record_visible(scope, "vault_only", "u1"))

    def test_admin_scope_has_no_sql_restriction(self):
        self.assertIsNone(ent.scope_sql(ent.scope_for({"is_admin": True})))
        sql, params = ent.scope_sql(ent.scope_for(None))
        self.assertEqual(params, ["free_pool"])
        self.assertNotIn("assigned_user_id = ?", sql)

    def test_anonymous_never_passes_can_view(self):
        storage = mock.Mock()
        self.assertFalse(ent.can_view(storage, None, "stations", "k"))
        storage.record_visibility.assert_not_called()


class _PgRecorder:
    """Records (sql, params) for an offline PostgresStorage."""

    def __init__(self):
        self.calls = []

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), list(params or [])))
        return self

    def fetchone(self):
        return {"n": 0}

    def fetchall(self):
        return []


class PostgresScopeSql(unittest.TestCase):
    """Production runs PostgreSQL: the scope reaches every pg query, with
    placeholders and parameters aligned (no live database needed)."""

    def _store(self):
        import threading
        from database.pg_store import PostgresStorage
        st = PostgresStorage.__new__(PostgresStorage)
        st._lock = threading.RLock()
        st._owns_conn = False
        st._dsn = None
        st._search_path = None
        st._conn = _PgRecorder()
        st._guard_conn = None
        return st

    def _assert_scoped(self, calls, user_id):
        self.assertTrue(calls)
        for sql, params in calls:
            self.assertIn("COALESCE(visibility_tier, 'vault_only') IN (%s)", sql)
            self.assertIn("COALESCE(assigned_user_id, '') = %s", sql)
            self.assertEqual(sql.count("%s"), len(params), sql)
            self.assertIn(user_id, params)
            self.assertNotIn("?", sql)

    def test_lists_carry_the_scope(self):
        scope = ent.scope_for({"user_id": "u_pg", "plan": "free"})
        for name, call in (
                ("stations", lambda st: st.list_stations(
                    limit=5, q="x", exclude_dev=True,
                    exclude_quarantined=True, visibility=scope)),
                ("djs", lambda st: st.list_djs(
                    limit=5, q="x", exclude_dev=True, exclude_rejected=True,
                    visibility=scope)),
                ("industry_targets", lambda st: st.list_industry_targets(
                    category="music_blog", limit=5, visibility=scope))):
            with self.subTest(category=name):
                st = self._store()
                try:
                    call(st)
                except Exception:   # row shaping on the fake rows is moot
                    pass
                self._assert_scoped(st._conn.calls, "u_pg")

    def test_record_visibility_reads_the_organizations_table(self):
        st = self._store()
        st._auth_read_one = lambda sql, params=(): (
            st._conn.calls.append((sql, list(params))) or None)
        self.assertIsNone(st.record_visibility("stations", "domain:x.org"))
        sql, params = st._conn.calls[-1]
        self.assertIn("FROM organizations WHERE identity_key=%s", sql)
        self.assertEqual(params, ["domain:x.org"])


class RouteDecisionCoverage(unittest.TestCase):
    """Every route has an entitlement decision, and the decision holds."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.storage = PersistenceService(
            os.path.join(cls._tmp.name, "routes.sqlite"))
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.addClassCleanup(cls.storage.close)
        cls.app = create_app(cls.storage)

    def _fastapi_routes(self):
        out = set()
        for route in self.app.routes:
            path = getattr(route, "path", "")
            if path.startswith("/api/"):
                for method in route.methods - {"HEAD", "OPTIONS"}:
                    out.add((method, path))
        return out

    def _stdlib_routes(self):
        return {(method, template) for method, _p, template, _q in ROUTE_TABLE}

    def test_every_route_has_an_entitlement_decision(self):
        for name, routes in (("fastapi", self._fastapi_routes()),
                             ("stdlib", self._stdlib_routes())):
            with self.subTest(server=name):
                missing = sorted(routes - set(DECISIONS))
                self.assertEqual(missing, [], "add these routes to DECISIONS "
                                 "with an explicit entitlement decision")

    def test_directory_routes_are_never_public_or_merely_session(self):
        for (method, path), decision in DECISIONS.items():
            if path.startswith(DIRECTORY_PREFIXES):
                with self.subTest(route=(method, path)):
                    self.assertIn(decision, ("list", "record", "admin",
                                             "automation", "operator"))

    def test_signed_out_callers_are_refused_by_every_gated_route(self):
        _user, starter = make_user(self.storage, "gate-starter@matrix.org")
        env = {"MIE_AUTOMATION_TOKEN": "matrix-automation-token",
               "MIE_OPERATOR_TOKEN": "matrix-operator-token"}
        client = TestClient(self.app, raise_server_exceptions=False)
        with mock.patch.dict(os.environ, env):
            for (method, template), decision in sorted(DECISIONS.items()):
                if decision in ("public", "list"):
                    continue
                path = re.sub(r"\{(\w+)\}",
                              lambda m: PARAM_SAMPLES[m.group(1)], template)
                for server in SERVERS:
                    if server == "fastapi":
                        if (method, template) not in self._fastapi_routes():
                            continue
                        status = client.request(method, path,
                                                json={}).status_code
                    else:
                        if (method, template) not in self._stdlib_routes():
                            continue
                        status, _ = dispatch(self.storage, method, path, {},
                                             b"{}", headers=None)
                    with self.subTest(server=server, route=(method, template)):
                        self.assertEqual(status, 401)
                if decision == "admin":
                    with self.subTest(route=(method, template), role="starter"):
                        if (method, template) in self._fastapi_routes():
                            self.assertEqual(client.request(
                                method, path, json={}, headers=starter
                            ).status_code, 403)
                        if (method, template) in self._stdlib_routes():
                            status, _ = dispatch(self.storage, method, path,
                                                 {}, b"{}", headers=starter)
                            self.assertEqual(status, 403)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
