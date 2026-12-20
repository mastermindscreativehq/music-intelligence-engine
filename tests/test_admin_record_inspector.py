"""Admin Chamber record inspector (Vault release manager -> View details).

The inspector (frontend/js/views/adminRecordDetail.js) adds no endpoint: it
reads the directory's own per-record endpoints, which gate on
``auth.entitlements.can_view``. These tests pin that contract on BOTH servers:

* an admin can read every endpoint the inspector calls for an unreleased
  (vault-only) record and for a record assigned to someone else, and the
  payloads carry the fields the inspector renders;
* nobody else can: non-admins get 404 (as for a missing record), signed-out
  callers 401;
* inspecting changes nothing (no tier, assignment or audit-log change);
* the frontend wiring keeps selection and inspection separate and the
  inspector module stays read-only.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.test_entitlements_matrix import SERVERS, _Fixture

FRONTEND = Path(__file__).resolve().parents[1] / "frontend" / "js" / "views"


class InspectorEndpoints(_Fixture):

    def _paths(self, slot):
        key, dj, tgt = self.station[slot], self.dj[slot], self.target[slot]
        return {
            "stations": [f"/api/v1/stations/{key}/intelligence",
                         f"/api/v1/stations/{key}/verification"],
            "djs": [f"/api/v1/djs/{dj}"],
            "industry_targets": [f"/api/v1/industry-targets/{tgt}"],
        }

    def test_vault_rows_supply_tier_and_assignee(self):
        status, body = self.call("stdlib", "admin", "GET", "/api/v1/admin/vault",
                                 params={"category": "djs", "assignment": "assigned"})
        self.assertEqual(status, 200)
        rows = {r["record_id"]: r for r in body["data"]["records"]}
        row = rows[self.dj["pro_assigned"]]
        self.assertEqual(row["assigned_user_id"], self.users["pro"]["user_id"])
        self.assertEqual(row["assigned_user_email"], "pro@matrix.org")
        self.assertEqual(row["visibility_tier"], "free_pool")

    def test_admin_reads_unreleased_and_foreign_assigned_records(self):
        for server in SERVERS:
            for slot in ("vault", "pro_assigned"):
                for category, paths in self._paths(slot).items():
                    for path in paths:
                        with self.subTest(server=server, slot=slot, path=path):
                            status, body = self.call(server, "admin", "GET", path)
                            self.assertEqual(status, 200, body)

    def test_payloads_carry_the_fields_the_inspector_renders(self):
        _, intel = self.call("stdlib", "admin", "GET",
                             f"/api/v1/stations/{self.station['vault']}/intelligence")
        data = intel["data"]
        for key in ("station", "emails", "phone_numbers", "contacts",
                    "submission", "submission_status", "intelligence_level"):
            self.assertIn(key, data)
        station = data["station"]
        for key in ("identity_key", "name", "website", "domain", "genres",
                    "research_status", "source_urls", "discovered_at"):
            self.assertIn(key, station)
        # Tier and assignee are not part of every detail payload; the
        # inspector takes them from the admin vault row (GET /admin/vault).
        # Operator identity never leaks through the inspector either.
        self.assertNotIn("operator_overrides", station.get("raw_metadata") or {})

        _, dj = self.call("stdlib", "admin", "GET", f"/api/v1/djs/{self.dj['pro_assigned']}")
        for key in ("channels", "submission_routes", "classification_status",
                    "source_urls"):
            self.assertIn(key, dj["data"])

        _, tgt = self.call("stdlib", "admin", "GET",
                           f"/api/v1/industry-targets/{self.target['vault']}")
        for key in ("category", "channels", "source_urls"):
            self.assertIn(key, tgt["data"])

    def test_non_admins_cannot_inspect_unreleased_records(self):
        for server in SERVERS:
            for role in ("starter", "pro", "label"):
                for paths in self._paths("vault").values():
                    for path in paths:
                        with self.subTest(server=server, role=role, path=path):
                            status, _ = self.call(server, role, "GET", path)
                            self.assertEqual(status, 404)
            for paths in self._paths("vault").values():
                for path in paths:
                    with self.subTest(server=server, role="anonymous", path=path):
                        status, _ = self.call(server, "anonymous", "GET", path)
                        self.assertEqual(status, 401)

    def test_inspecting_changes_nothing(self):
        ids = {"stations": self.station, "djs": self.dj, "industry_targets": self.target}
        before = {c: self.storage.vault_record_states(c, list(v.values())) for c, v in ids.items()}
        _, audit_before = self.storage.list_admin_audit()
        for server in SERVERS:
            for slot in ("vault", "mine", "pro_assigned"):
                for paths in self._paths(slot).values():
                    for path in paths:
                        self.call(server, "admin", "GET", path)
        after = {c: self.storage.vault_record_states(c, list(v.values())) for c, v in ids.items()}
        _, audit_after = self.storage.list_admin_audit()
        self.assertEqual(before, after)
        self.assertEqual(audit_before, audit_after)


class InspectorFrontendWiring(unittest.TestCase):

    def setUp(self):
        self.admin = (FRONTEND / "admin.js").read_text(encoding="utf-8")
        self.inspector = (FRONTEND / "adminRecordDetail.js").read_text(encoding="utf-8")

    def test_vault_rows_offer_title_and_view_details_actions(self):
        self.assertIn('import { openRecordDetail } from "./adminRecordDetail.js";', self.admin)
        self.assertIn('"View details"', self.admin)
        self.assertIn("record-open", self.admin)

    def test_checkbox_and_row_do_not_open_the_inspector(self):
        vault = self.admin[self.admin.index("function vaultTab"):self.admin.index("function usersTab")]
        # The checkbox only toggles selection; no row-level click handler exists.
        box_line = next(l for l in vault.splitlines() if "box.addEventListener" in l)
        self.assertNotIn("inspect", box_line)
        self.assertNotRegex(vault, r'el\("tr",\s*\{\s*[^}]*onClick')

    def test_inspector_is_read_only(self):
        calls = set(re.findall(r"api\.(\w+)\(", self.inspector))
        self.assertEqual(calls, {"intelligence", "verification", "dj", "industryTarget"})
        for forbidden in ("api.releaseVault", "api.delete", "sendJson(", "send(", "method:"):
            self.assertNotIn(forbidden, self.inspector)

    def test_external_links_are_http_only(self):
        # Scraped URLs must never become javascript:/data: hrefs.
        self.assertIn(r"/^https?:\/\//i.test(value)", self.inspector)


if __name__ == "__main__":
    unittest.main()
