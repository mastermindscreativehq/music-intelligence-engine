"""Radio Station Intelligence v2: evidence assessment (pure, no network).

Fixtures cover a genuine station, a news article, a university article, a
missing website, an invalid contact, a missing submission route, the identity
score cap, and stale evidence. Every status comes from stored evidence only.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from discovery.radio import assessment as A

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
RECENT = (NOW - timedelta(days=3)).isoformat()
OLD = (NOW - timedelta(days=400)).isoformat()


def _station(**overrides) -> dict:
    station = {
        "identity_key": "domain:kxyz.example",
        "name": "KXYZ Community Radio",
        "website": "https://kxyz.example/",
        "source_urls": ["https://kxyz.example/", "https://kxyz.example/about"],
        "social_urls": {},
        "city": "Portland", "state_or_region": "Oregon",
        "country": "United States", "market_area": "Portland",
        "genres": ["indie"], "formats": [],
        "last_observed_at": RECENT,
        "raw_metadata": {
            "qualification": {
                "verdict": "qualified", "kind": "station_site",
                "evidence": ["callsign", "frequency", "listen_air", "schedule"],
                "evaluated_at": RECENT,
            },
            "useful_pages": [
                {"category": "programming", "url": "https://kxyz.example/schedule",
                 "reachable": True, "discovered_at": RECENT,
                 "source_url": "https://kxyz.example/"},
                {"category": "send_music", "url": "https://kxyz.example/submit",
                 "reachable": True, "discovered_at": RECENT,
                 "source_url": "https://kxyz.example/"},
            ],
            "location_evidence": [
                {"field": "city", "value": "Portland", "method": "region_rule",
                 "source_url": "https://kxyz.example/about",
                 "source_type": "about_page", "discovered_at": RECENT},
            ],
            "genre_sources": {"indie": [
                {"source_url": "https://kxyz.example/schedule",
                 "observed_at": RECENT}]},
        },
    }
    station.update(overrides)
    return station


FETCHES = [{"url": "https://kxyz.example/", "ok": True, "fetched_at": RECENT}]
CONTACTS = [{"contact_uid": "c1", "name": "Dana Reyes",
             "role": "music_director", "email": "music@kxyz.example",
             "source_url": "https://kxyz.example/staff",
             "provenance": [{"discovered_at": RECENT}]}]
SUBMISSION = {"submission_email": "submit@kxyz.example",
              "methods": {"methods": ["email"]},
              "instructions": {"value": "MP3 links only",
                               "source_url": "https://kxyz.example/submit"},
              "restrictions": [{"restriction": "genre_restriction",
                                "value": "No country music"}]}


def _assess(station=None, **kw):
    args = {"emails": [], "contacts": CONTACTS, "submission": SUBMISSION,
            "fetches": FETCHES, "now": NOW}
    args.update(kw)
    return A.assess_station(station or _station(), **args)


class GenuineStation(unittest.TestCase):
    def test_all_core_claims_verified_and_pro_eligible(self):
        a = _assess()
        c = a["claims"]
        for name in ("station_identity", "official_website",
                     "broadcast_activity", "submission_route"):
            self.assertEqual(c[name]["status"], A.VERIFIED, name)
        self.assertEqual(c["contacts"][0]["status"], A.VERIFIED)
        self.assertTrue(a["eligibility"]["free_pool"]["eligible"])
        self.assertTrue(a["eligibility"]["pro_pool"]["eligible"])
        self.assertEqual(a["status"], A.VERIFIED)

    def test_every_claim_keeps_provenance(self):
        a = _assess()
        for name in ("station_identity", "official_website",
                     "broadcast_activity", "submission_route"):
            claim = a["claims"][name]
            self.assertTrue(claim["sources"], name)
            self.assertTrue(claim["method"], name)
            self.assertTrue(claim["observed_at"], name)
            self.assertIn("status", claim)

    def test_submission_details_captured_verbatim(self):
        route = _assess()["claims"]["submission_route"]
        self.assertEqual(route["route_type"], A.ROUTE_VERIFIED)
        self.assertEqual(route["instructions"], "MP3 links only")
        self.assertEqual(route["genre_restrictions"][0]["value"],
                         "No country music")

    def test_score_is_integer_and_explained(self):
        s = _assess()["score"]
        self.assertIsInstance(s["total"], int)
        self.assertEqual(set(s["components"]), set(A.WEIGHTS))
        self.assertEqual(sum(A.WEIGHTS.values()), 100)


class NotAStation(unittest.TestCase):
    def test_news_article_is_rejected(self):
        st = _station(website="https://www.nytimes.com/2026/arts/radio.html")
        st["raw_metadata"]["qualification"] = {
            "verdict": "rejected", "kind": "news_article",
            "reason": "news site", "evidence": [], "evaluated_at": RECENT}
        a = _assess(st, fetches=[])
        self.assertEqual(a["claims"]["station_identity"]["status"], A.REJECTED)
        self.assertFalse(a["eligibility"]["free_pool"]["eligible"])

    def test_university_article_mentioning_station_needs_review(self):
        st = _station(website="https://news.state-university.example/story")
        st["raw_metadata"]["qualification"] = {
            "verdict": "needs_review", "kind": "mentions_station",
            "evidence": ["self_reference"], "evaluated_at": RECENT}
        a = _assess(st, fetches=[])
        self.assertEqual(a["claims"]["station_identity"]["status"],
                         A.NEEDS_REVIEW)
        self.assertLessEqual(a["score"]["total"], A.CAP_IDENTITY_OTHER)

    def test_operator_exclusion_rejects(self):
        st = _station()
        st["raw_metadata"]["exclusion"] = {"active": True, "reason": "dup",
                                           "applied_at": RECENT}
        a = _assess(st)
        self.assertEqual(a["status"], A.REJECTED)
        self.assertIn("operator excluded",
                      a["eligibility"]["free_pool"]["failed"])


class MissingEvidence(unittest.TestCase):
    def test_missing_website_is_not_found_and_ineligible(self):
        a = _assess(_station(website=None), fetches=[])
        self.assertEqual(a["claims"]["official_website"]["status"],
                         A.NOT_FOUND)
        self.assertNotEqual(a["status"], A.VERIFIED)
        self.assertFalse(a["eligibility"]["free_pool"]["eligible"])

    def test_invalid_contact_is_rejected_never_repaired(self):
        bad = [dict(CONTACTS[0], email="not-an-email")]
        a = _assess(contacts=bad)
        self.assertEqual(a["claims"]["contacts"][0]["status"], A.REJECTED)
        self.assertEqual(a["claims"]["contacts"][0]["value"], "not-an-email")

    def test_missing_route_blocks_pro_without_named_music_contact(self):
        st = _station()
        st["raw_metadata"]["useful_pages"] = [
            p for p in st["raw_metadata"]["useful_pages"]
            if p["category"] != "send_music"]
        general = [dict(CONTACTS[0], role="station_manager")]
        a = _assess(st, submission=None, contacts=general)
        self.assertEqual(a["claims"]["submission_route"]["status"],
                         A.NOT_FOUND)
        self.assertTrue(a["eligibility"]["free_pool"]["eligible"])
        self.assertFalse(a["eligibility"]["pro_pool"]["eligible"])

    def test_off_domain_email_is_found_unverified(self):
        a = _assess(contacts=[dict(CONTACTS[0], email="kxyz@gmail.com")])
        claim = a["claims"]["contacts"][0]
        self.assertEqual(claim["status"], A.FOUND_UNVERIFIED)
        self.assertIn("free-mail address", claim["reasons"])

    def test_nothing_is_fabricated_for_absent_contacts(self):
        a = _assess(contacts=[], submission=None)
        self.assertEqual(a["claims"]["contacts"], [])
        self.assertFalse(a["eligibility"]["free_pool"]["eligible"])


class IdentityCap(unittest.TestCase):
    def test_strong_classification_cannot_compensate_for_identity(self):
        st = _station(source_urls=["https://kxyz.example/"])
        st["raw_metadata"]["useful_pages"] = []   # no corroborating page
        st["raw_metadata"]["qualification"]["evidence"] = [
            "callsign", "frequency", "listen_air"]
        a = _assess(st)
        self.assertEqual(a["claims"]["station_identity"]["status"],
                         A.FOUND_UNVERIFIED)
        self.assertLessEqual(a["score"]["total"],
                             A.CAP_IDENTITY_FOUND_UNVERIFIED)
        self.assertIsNotNone(a["score"]["cap_reason"])
        self.assertFalse(a["eligibility"]["free_pool"]["eligible"])


class Freshness(unittest.TestCase):
    def test_stale_evidence_becomes_needs_review(self):
        st = _station()
        st["raw_metadata"]["qualification"]["evaluated_at"] = OLD
        for page in st["raw_metadata"]["useful_pages"]:
            page["discovered_at"] = OLD
        a = _assess(st, fetches=[{"url": "https://kxyz.example/", "ok": True,
                                  "fetched_at": OLD}])
        website = a["claims"]["official_website"]
        self.assertEqual(website["status"], A.NEEDS_REVIEW)
        self.assertTrue(website["stale"])
        self.assertEqual(website["previous_status"], A.VERIFIED)
        self.assertFalse(a["eligibility"]["pro_pool"]["eligible"])
        self.assertIn("official_website", a["stale"])

    def test_route_freshness_threshold_is_shorter_than_contacts(self):
        self.assertLess(A.FRESHNESS_DAYS["submission_route"],
                        A.FRESHNESS_DAYS["contacts"])


class ReleaseCheck(unittest.TestCase):
    def test_unassessed_is_not_eligible(self):
        self.assertEqual(A.eligible_for(None, "free_pool"),
                         (False, ["not yet assessed"]))

    def test_vault_only_always_allowed(self):
        self.assertEqual(A.eligible_for(None, "vault_only"), (True, []))


if __name__ == "__main__":
    unittest.main()
