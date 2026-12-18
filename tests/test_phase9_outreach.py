"""Phase 9: outreach provider abstraction + message/history records.

Covers the approved boundaries:

- ``outreach.providers``: the EmailProvider interface, status vocabulary
  (canonical lifecycle ready | sent | responded | follow_up | closed, plus
  the honest terminal failed; opened_in_email remains an attempt event), and
  the non-sending local stub — nothing may claim delivery without a
  provider-confirmed send.
- ``outreach.service`` over the SQLite repository: create, list, get, and
  attempt/status recording as an append-only ledger.
- ``backend.routes`` dispatch contract for /api/v1/outreach + event.
- Live stdlib webapp over HTTP for a full round-trip.

No real email is ever transmitted here.
"""

import json
import tempfile
import unittest

from auth.service import AuthService
from backend.routes import ROUTE_TABLE, dispatch
from database.service import PersistenceService
from outreach import providers, service as osvc


def _payload(**over):
    base = {
        "recipient": {
            "contact_uid": "cu_wfmu_1",
            "identity_key": "domain:wfmu.org",
            "name": "Jessica Romoff",
            "role": "music_director",
            "organization": "WFMU",
            "email": "jessica@wfmu.org",
            "source_url": "https://wfmu.org/about",
        },
        "track": {"track_id": "sha256:abc123",
                  "original_filename": "grace.mp3", "status": "ready",
                  "size_bytes": 4106},
        "context": {"artist": {"name": "Datiam"}},
        "subject": "New music for WFMU",
        "message": "Hi Jessica, please consider our track.",
        "from": "me@example.com",
        "sharing": {"mode": "private_link",
                    "url": "https://listen.example/t/abc123"},
    }
    base.update(over)
    return base


class ProviderAbstractionTests(unittest.TestCase):
    def test_status_vocabulary(self):
        # Record statuses follow the canonical lifecycle READY -> SENT ->
        # RESPONDED -> FOLLOW-UP -> CLOSED (plus honest 'failed');
        # OPENED_IN_EMAIL is a handoff ATTEMPT event, not a stored status.
        self.assertEqual([s.value for s in providers.DeliveryStatus],
                         ["ready", "opened_in_email", "sent", "responded",
                          "follow_up", "failed", "closed"])
        self.assertEqual(tuple(osvc.OUTREACH_STATUSES),
                         ("ready", "sent", "responded", "follow_up",
                          "failed", "closed"))
        self.assertEqual(tuple(osvc.OUTREACH_EVENTS),
                         ("opened_in_email", "sent", "responded",
                          "follow_up", "failed", "closed"))

    def test_local_stub_never_claims_delivery(self):
        stub = providers.default_provider()
        self.assertEqual(stub.name, "local")
        with self.assertRaises(NotImplementedError):
            stub.send(providers.EmailEnvelope(to=["x@y.z"]))
        self.assertIsNone(stub.status_of("m1"))

    def test_mailto_provider_never_claims_send_or_attach(self):
        p = providers.MailtoProvider()
        self.assertFalse(p.can(providers.CAN_ATTACH))
        self.assertEqual(p.capabilities(), {providers.CAN_SEND,
                                            providers.CAN_ERRORS})
        res = p.send(providers.EmailEnvelope(
            to=["jessica@wfmu.org"], subject="Hi", body="Body text"))
        self.assertTrue(res.ok)
        self.assertIn("mailto:jessica@wfmu.org?", res.message_id)
        self.assertIn("subject=Hi", res.message_id)

    def test_mailto_without_recipient_fails(self):
        res = providers.MailtoProvider().send(
            providers.EmailEnvelope(to=[], subject="x"))
        self.assertFalse(res.ok)
        self.assertEqual(res.status, providers.DeliveryStatus.FAILED)


class OutreachRepositoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite",
                                                delete=False)
        self._tmp.close()
        self.svc = PersistenceService(self._tmp.name)

    def tearDown(self):
        self.svc.close()
        import os
        os.unlink(self._tmp.name)

    def test_create_lists_and_records_event(self):
        rec = osvc.create_outreach(self.svc, payload=_payload())
        self.assertTrue(rec["outreach_id"].startswith("om_"))
        self.assertEqual(rec["status"], "ready")
        self.assertEqual(rec["recipient"]["email"], "jessica@wfmu.org")
        self.assertEqual(rec["track"]["track_id"], "sha256:abc123")
        self.assertEqual(rec["attempts"], [])
        self.assertEqual(rec["links"]["self"],
                         f"/api/v1/outreach/{rec['outreach_id']}")

        rows, total = osvc.list_outreach(self.svc)
        self.assertEqual(total, 1)

        # Mail-client handoff is recorded as an attempt but never promoted
        # to a stored status: the record stays 'ready'.
        updated = osvc.record_outreach_event(
            self.svc, rec["outreach_id"], event="opened_in_email",
            meta={"channel": "mailto"})
        self.assertEqual(updated["status"], "ready")
        self.assertEqual(len(updated["attempts"]), 1)
        self.assertEqual(updated["attempts"][0]["event"],
                         "opened_in_email")
        self.assertEqual(updated["attempts"][0]["meta"]["channel"],
                         "mailto")

    def test_canonical_lifecycle_transitions(self):
        rec = osvc.create_outreach(self.svc, payload=_payload())
        self.assertEqual(rec["status"], "ready")
        rec = osvc.record_outreach_event(self.svc, rec["outreach_id"],
                                         event="sent")
        self.assertEqual(rec["status"], "sent")
        rec = osvc.record_outreach_event(self.svc, rec["outreach_id"],
                                         event="responded")
        self.assertEqual(rec["status"], "responded")
        rec = osvc.record_outreach_event(self.svc, rec["outreach_id"],
                                         event="follow_up")
        self.assertEqual(rec["status"], "follow_up")
        rec = osvc.record_outreach_event(self.svc, rec["outreach_id"],
                                         event="closed")
        self.assertEqual(rec["status"], "closed")
        self.assertEqual([a["event"] for a in rec["attempts"]],
                         ["sent", "responded", "follow_up", "closed"])

    def test_create_requires_email(self):
        with self.assertRaises(ValueError):
            osvc.create_outreach(self.svc, payload=_payload(
                recipient={"name": "No Email"}))

    def test_unknown_event_rejected(self):
        rec = osvc.create_outreach(self.svc, payload=_payload())
        with self.assertRaises(ValueError):
            osvc.record_outreach_event(
                self.svc, rec["outreach_id"], event="draft")
        with self.assertRaises(ValueError):
            osvc.record_outreach_event(
                self.svc, rec["outreach_id"], event="bogus")
        with self.assertRaises(LookupError):
            osvc.record_outreach_event(
                self.svc, "om_nope", event="sent")

    def test_list_status_filter(self):
        osvc.create_outreach(self.svc, payload=_payload())
        osvc.create_outreach(self.svc, payload=_payload(
            recipient={"contact_uid": "cu2", "name": "B",
                       "email": "b@example.com"}))
        _, total = osvc.list_outreach(self.svc, status="ready")
        self.assertEqual(total, 2)
        _, total = osvc.list_outreach(self.svc, status="sent")
        self.assertEqual(total, 0)

    def test_get_unknown_is_none(self):
        self.assertIsNone(osvc.get_outreach(self.svc, "om_nope"))


class OutreachDispatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite",
                                                delete=False)
        self._tmp.close()
        self.svc = PersistenceService(self._tmp.name)
        # Outreach is personal data: the dispatch adapter requires a real
        # session token for every outreach route (pinned by
        # test_anonymous_access_is_unauthorized).
        self.auth = AuthService(self.svc)
        user = self.auth.create_user("phase9@example.com")
        self.headers = {
            "authorization": "Bearer " + self.auth.create_session(
                user["user_id"])["session_token"],
        }
        # Outreach may only name a directory record the caller can view
        # (entitled_reads.guard_outreach_recipient), so the station this
        # test writes to is stored and released into the free pool.
        from tests.test_entitlements_matrix import _station_record
        from tests.test_phase8_submissions import _identity_key
        station = _station_record("wfmu")
        self.svc.ingest_intelligence([station], source="tests")
        self.station_key = _identity_key(station)
        self.svc.vault_release("stations", [self.station_key], "free_pool")

    def tearDown(self):
        self.svc.close()
        import os
        os.unlink(self._tmp.name)

    def test_post_get_event_roundtrip(self):
        payload = _payload()
        payload["recipient"]["identity_key"] = self.station_key
        body = json.dumps(payload).encode("utf-8")
        status, env = dispatch(self.svc, "POST", "/api/v1/outreach", {},
                               body, headers=self.headers)
        self.assertEqual(status, 201)
        self.assertTrue(env["ok"])
        oid = env["data"]["outreach_id"]

        status2, env2 = dispatch(self.svc, "GET",
                                 f"/api/v1/outreach/{oid}", {},
                                 headers=self.headers)
        self.assertEqual(status2, 200)
        self.assertEqual(env2["data"]["status"], "ready")

        status3, env3 = dispatch(
            self.svc, "POST", f"/api/v1/outreach/{oid}/event", {},
            json.dumps({"event": "opened_in_email",
                        "meta": {"channel": "mailto"}}).encode("utf-8"),
            headers=self.headers)
        self.assertEqual(status3, 200)
        self.assertEqual(env3["data"]["status"], "ready")
        self.assertEqual(env3["data"]["attempts"][0]["event"],
                         "opened_in_email")

        status4, env4 = dispatch(self.svc, "GET", "/api/v1/outreach", {},
                                 headers=self.headers)
        self.assertEqual(status4, 200)
        self.assertEqual(env4["data"]["total"], 1)

    def test_missing_email_is_400(self):
        status, env = dispatch(
            self.svc, "POST", "/api/v1/outreach", {},
            json.dumps({"recipient": {"name": "x"}}).encode("utf-8"),
            headers=self.headers)
        self.assertEqual(status, 400)
        self.assertFalse(env["ok"])

    def test_unknown_outreach_is_404(self):
        status, env = dispatch(self.svc, "GET",
                               "/api/v1/outreach/om_deadbeef", {},
                               headers=self.headers)
        self.assertEqual(status, 404)
        self.assertEqual(env["error"]["code"], "outreach_not_found")

    def test_anonymous_access_is_unauthorized(self):
        # Fail-closed: no (or garbage) bearer token means no outreach at
        # all — no create, no list, no detail — and nothing is written.
        for headers in ({}, {"authorization": "Bearer nope"}):
            with self.subTest(headers=headers):
                status, env = dispatch(
                    self.svc, "POST", "/api/v1/outreach", {},
                    json.dumps(_payload()).encode("utf-8"), headers=headers)
                self.assertEqual((status, env["error"]["code"]),
                                 (401, "unauthorized"))
                status, env = dispatch(self.svc, "GET", "/api/v1/outreach",
                                       {}, headers=headers)
                self.assertEqual((status, env["error"]["code"]),
                                 (401, "unauthorized"))
                status, env = dispatch(
                    self.svc, "GET", "/api/v1/outreach/om_deadbeef", {},
                    headers=headers)
                self.assertEqual((status, env["error"]["code"]),
                                 (401, "unauthorized"))
        _rows, total = osvc.list_outreach(self.svc)
        self.assertEqual(total, 0)

    def test_route_table_defines_outreach(self):
        verbs = {(m, template) for m, _p, template, _q in ROUTE_TABLE}
        self.assertIn(("POST", "/api/v1/outreach"), verbs)
        self.assertIn(("GET", "/api/v1/outreach"), verbs)
        self.assertIn(("POST", "/api/v1/outreach/{outreach_id}/event"),
                      verbs)
        self.assertIn(("GET", "/api/v1/outreach/{outreach_id}"), verbs)


# ---------------------------------------------------------------------------
# Postgres structural contract (offline): verifies the PG storage and
# migration file satisfy the outreach surface so prod gets them on deploy.
# ---------------------------------------------------------------------------

class PostgresOutreachContractTests(unittest.TestCase):
    def test_pg_storage_exposes_outreach_methods(self):
        from database.pg_store import PostgresStorage
        need = {
            "save_outreach", "get_outreach", "list_outreach",
            "append_outreach_attempt", "set_outreach_status",
            "get_outreach_attempts",
        }
        actual = {m for m in dir(PostgresStorage)
                  if not m.startswith("_") and callable(getattr(PostgresStorage, m))}
        missing = need - actual
        self.assertFalse(missing, f"PostgresStorage missing outreach methods: {missing}")
        self.assertTrue(hasattr(PostgresStorage, "_outreach_from_row"))

    def test_pg_migration_tail_is_outreach(self):
        from database.schema_migrations import load_pg_migrations
        migrations = load_pg_migrations()
        names = {name for _v, name, _sql in migrations}
        self.assertIn("0003_outreach.sql", names)
        self.assertIn("0004_webform_outreach.sql", names)
        self.assertIn("0005_outreach_status.sql", names)
        # 0005 adopts the canonical lifecycle vocabulary non-destructively.
        outreach5 = next(sql for _v, name, sql in migrations
                         if name == "0005_outreach_status.sql")
        self.assertIn("'ready', 'sent', 'responded', 'follow_up'", outreach5)
        self.assertIn("'opened_in_email', 'sent', 'responded', 'follow_up'",
                      outreach5)
        self.assertIn("WHERE status IN ('draft', 'opened_in_email')",
                      outreach5)

    def test_repository_protocol_includes_outreach(self):
        from database.repository import IntelligenceRepository
        need = {
            "save_outreach", "get_outreach", "list_outreach",
            "append_outreach_attempt", "set_outreach_status",
            "get_outreach_attempts",
        }
        actual = {m for m in dir(IntelligenceRepository)
                  if not m.startswith("__")}
        missing = need - actual
        self.assertFalse(missing, f"Protocol missing: {missing}")


if __name__ == "__main__":
    unittest.main()
