"""SerpAPI key cutover: rotating the key without losing or bypassing usage.

* Usage that finished before the cutover stops counting against the new key;
  its records never change.
* Unfinished reservations, and runs finished or settled after the cutover,
  still count. SerpAPI's own remaining count minus the reserve stays a ceiling.
* No cutover, or one naming another key, leaves the budget exactly as it was.
* SQLite and PostgreSQL agree (PostgreSQL half: ``MIE_TEST_PG_DSN``).

No network: the Account API is a stand-in, and the keys are made up.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

from backend import admin_ops
from backend.app import create_app
from backend.routes import dispatch
from crawler.http import FetchResult
from database.service import PersistenceService
from database.vault_store import KeyCutoverError
from discovery import serpapi_budget as sb
from discovery import spend
from tests._db_safety import SKIP_REASON, OfflineAccountFetcher, pg_test_dsn
from tests.entitlement_helpers import make_user
from tests.test_reservation_settlement import (
    ADMIN, REASON, _LiveDb, _rid, _row, _sqlite_at)

OLD_KEY = "01d" + "a" * 61
NEW_KEY = "2e3" + "b" * 61
THIRD_KEY = "3c4" + "d" * 61
FP = sb.key_fingerprint
ENV = {
    "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "8",
    "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "56",
    "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
    "MIE_SERPAPI_BILLING_CYCLE_DAY": "16",
    "MIE_SERPAPI_RESERVE": "5",
    "MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
    "MIE_SPEND_LOCK_TIMEOUT_SECONDS": "",
    "SERPAPI_API_KEY": NEW_KEY,
}
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
CUT = datetime(2026, 11, 23, 8, 0, tzinfo=timezone.utc)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
WHY = "Rotated after the old key ran out of searches"


class AccountFetcher:
    """Account API stand-in. ``left=None`` behaves as unavailable."""

    def __init__(self, left=250, renewal="2026-12-16"):
        self.left, self.renewal, self.calls = left, renewal, 0

    def fetch(self, url, timeout=None, **_kw):
        self.calls += 1
        if self.left is None:
            return OfflineAccountFetcher().fetch(url)
        return FetchResult(
            url="https://serpapi.invalid/account.json", status=200,
            body=json.dumps({"plan_searches_left": self.left,
                             "searches_per_month": 250,
                             "plan_renewal_date": self.renewal,
                             "api_key": NEW_KEY}))


def snap(left=250, at=NOW, renewal="2026-12-16"):
    return sb.AccountSnapshot(250, left, 0, None, renewal, at.isoformat())


def old_usage():
    """What production looks like: 50 a day under the old key, 400 in all."""
    rows = []
    for d in range(8):
        for n, count in enumerate((8, 7, 7, 7, 7, 7, 7)):
            start = datetime(2026, 11, 16 + d, 5, n, tzinfo=timezone.utc)
            rows.append(_row(_rid(1000 + d * 10 + n), start, count,
                             completed=start + timedelta(minutes=5)))
    return rows


def put_cutover(store, at=CUT, key=NEW_KEY, left=250, renewal="2026-12-16",
                actor=ADMIN, reason=WHY):
    """The storage write alone (the Account API step is tested separately),
    dated exactly when the key was first seen."""
    store.note_serpapi_key_first_seen(FP(key), seen_at=at)
    return store.record_serpapi_key_cutover(
        cutover_at=at, key_fingerprint=FP(key), searches_left=left,
        plan_allowance=250, renewal_date=renewal,
        checked_at=NOW.isoformat(), reason=reason, actor=actor)


class _Store(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "k.db"))
        self.addCleanup(self.repo.close)
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.use_account(None)
        self.addCleanup(sb.set_account_fetcher, OfflineAccountFetcher())

    def use_account(self, left, **kw):
        fetcher = AccountFetcher(left, **kw)
        sb.set_account_fetcher(fetcher)
        return fetcher

    def seed(self, *rows):
        for r in rows:
            self.repo.record_discovery_job(r)

    def state(self, at=NOW, account=None):
        return sb.compute_state(self.repo, now=at, account=account,
                                use_account=False)

    def reserve(self, account=None, at=NOW):
        with spend.ledger_guard(self.repo, prefetch=False):
            return spend.reserve_budget(self.repo, now=at, account=account)


class OldUsageIsExcluded(_Store):

    def test_production_case_blocked_without_and_free_with_a_cutover(self):
        self.seed(*old_usage())
        before = self.state(account=snap())
        self.assertEqual((before.used_cycle, before.used_rolling_168h),
                         (400, 350))
        self.assertEqual(before.daily_total, 0)
        self.assertIsNone(before.key_cutover)
        ledger = self.repo.list_discovery_jobs(limit=500)

        put_cutover(self.repo)
        after = self.state(account=snap())
        self.assertEqual((after.used_cycle, after.used_rolling_168h,
                          sum(after.used_today.values())), (0, 0, 0))
        self.assertEqual((after.daily_total, after.limiting_factor),
                         (8, "daily_limit"))
        self.assertTrue(after.key_cutover["applied"])
        self.assertEqual(after.key_cutover["excluded_requests"], 400)
        # History is read differently, never rewritten.
        self.assertEqual(self.repo.list_discovery_jobs(limit=500), ledger)

    def test_boundary_is_exact(self):
        us = timedelta(microseconds=1)
        put_cutover(self.repo)
        self.seed(_row(_rid(1), CUT - HOUR, 1, completed=CUT - us))
        self.assertEqual(self.state().used_rolling_168h, 0)
        self.seed(_row(_rid(2), CUT - HOUR, 2, completed=CUT))
        self.assertEqual(self.state().used_rolling_168h, 2)

    def test_run_that_spans_the_cutover_counts_in_full(self):
        put_cutover(self.repo)
        self.seed(_row(_rid(1), CUT - HOUR, 6, completed=CUT + HOUR))
        s = self.state()
        self.assertEqual((s.used_cycle, s.used_rolling_168h,
                          sum(s.used_today.values())), (6, 6, 6))

    def test_unreadable_finish_time_always_counts(self):
        put_cutover(self.repo)
        self.seed({**_row(_rid(1), CUT - DAY, 4), "status": "completed",
                   "completed_at": "not a time"})
        self.assertEqual(self.state().used_rolling_168h, 4)


class NewUsageAndLimits(_Store):

    def setUp(self):
        super().setUp()
        self.seed(*old_usage())
        put_cutover(self.repo)

    def test_daily_limit(self):
        self.seed(_row(_rid(1), CUT + HOUR, 5, completed=CUT + 2 * HOUR))
        s = self.state(account=snap())
        self.assertEqual((s.used_cycle, s.used_rolling_168h,
                          sum(s.used_today.values())), (5, 5, 5))
        self.assertEqual(self.reserve(snap()), 3)
        self.seed(_row(_rid(2), NOW, 3))
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve(snap())

    def test_rolling_168_hour_limit(self):
        at = CUT + 6 * DAY
        self.seed(_row(_rid(1), CUT + HOUR, 53, completed=CUT + HOUR))
        s = self.state(at, snap(197, at))
        self.assertEqual((s.limiting_factor, s.daily_total),
                         ("weekly_window", 3))
        s = self.state(CUT + HOUR + 7 * DAY, snap(197, at))
        self.assertEqual((s.used_rolling_168h, s.limiting_factor),
                         (0, "daily_limit"))

    def test_billing_cycle_limit_and_renewal(self):
        self.seed(_row(_rid(1), CUT + HOUR, 247, completed=CUT + HOUR))
        at = CUT + 10 * DAY
        # SerpAPI may bill less than MIE counts; MIE's own ceiling still holds.
        s = self.state(at, snap(200, at))
        self.assertEqual((s.limiting_factor, s.daily_total),
                         ("billing_cycle", 3))
        renewed = datetime(2026, 12, 16, 1, tzinfo=timezone.utc)
        s = self.state(renewed, snap(250, renewed, "2027-01-16"))
        self.assertEqual((s.used_cycle, s.daily_total), (0, 8))

    def test_account_remaining_and_reserve_are_a_ceiling(self):
        for left, want in ((250, 8), (13, 8), (12, 7), (6, 1), (5, 0), (0, 0)):
            with self.subTest(left=left):
                s = self.state(account=snap(left))
                self.assertEqual(s.daily_total, want)
                if want < 8:
                    self.assertEqual(s.limiting_factor, "serpapi_remaining")
                if not want:
                    with self.assertRaises(spend.SpendCapExceeded):
                        self.reserve(snap(left))

    def test_searches_the_account_api_has_not_seen_are_subtracted(self):
        # 12 left, 3 reserved in flight, 5 in reserve: 4 may still start.
        self.seed(_row(_rid(1), NOW - HOUR, 3))
        self.assertEqual(self.reserve(snap(12)), 4)
        # Finished after the snapshot was taken: still not reflected in it.
        self.seed(_row(_rid(1), NOW - HOUR, 3, completed=NOW))
        self.assertEqual(self.reserve(snap(12, NOW - timedelta(minutes=5))), 4)
        # Finished before a newer snapshot: SerpAPI already took it off.
        self.assertEqual(self.reserve(snap(9, NOW + timedelta(minutes=5))), 4)


class AccountApiUnavailable(_Store):

    def test_verified_count_bounds_the_key_until_it_renews(self):
        put_cutover(self.repo, left=20)
        s = self.state()
        self.assertEqual((s.daily_total, s.limiting_factor),
                         (8, "daily_limit"))
        at = NOW + 3 * DAY
        self.seed(_row(_rid(1), CUT + DAY, 12, completed=CUT + DAY))
        s = self.state(at)
        self.assertEqual((s.daily_total, s.limiting_factor),
                         (3, "cutover_allowance"))
        self.seed(_row(_rid(2), CUT + 2 * DAY, 3, completed=CUT + 2 * DAY))
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve(at=at)
        self.assertIn("Account API is unavailable", sb.display_summary(
            self.repo, now=at)["blocked_message"])
        # Usage older than the rolling window still counts against it.
        self.assertEqual(self.state(NOW + 12 * DAY).daily_total, 0)
        self.assertEqual(self.state(datetime(
            2026, 12, 16, 1, tzinfo=timezone.utc)).daily_total, 8)

    def test_a_wrong_cycle_day_cannot_renew_the_key_early(self):
        put_cutover(self.repo, left=10)
        self.seed(_row(_rid(1), CUT + HOUR, 5, completed=CUT + HOUR))
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_BILLING_CYCLE_DAY": "28"}):
            s = self.state(datetime(2026, 12, 10, tzinfo=timezone.utc))
        self.assertEqual((s.daily_total, s.limiting_factor),
                         (0, "cutover_allowance"))

    def test_unknown_renewal_date_uses_the_configured_cycle(self):
        put_cutover(self.repo, left=5, renewal=None)
        self.assertEqual(self.state().daily_total, 0)
        self.assertEqual(self.state(datetime(
            2026, 12, 17, tzinfo=timezone.utc)).daily_total, 8)

    def test_no_allowance_source_fails_closed(self):
        put_cutover(self.repo)
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}):
            with self.assertRaises(spend.AllowanceUnknown):
                self.reserve()


class ReservationsCannotBeBypassed(_Store):

    def test_unfinished_old_key_jobs_still_count(self):
        self.seed(*old_usage(), _row(_rid(1), CUT - 50 * DAY, 8),
                  _row(_rid(2), CUT - HOUR, 7, status="queued"))
        put_cutover(self.repo)
        s = self.state(account=snap())
        self.assertEqual((s.used_rolling_168h, s.unsettled_reservations,
                          s.unsettled_requests), (15, 2, 15))
        self.assertEqual(self.reserve(snap()), 1)     # 7 of today's 8 held

    def test_old_reservations_alone_can_still_block_the_new_key(self):
        self.seed(*[_row(_rid(i), CUT - (20 + i) * DAY, 8)
                    for i in range(1, 8)])
        put_cutover(self.repo)
        s = self.state(account=snap())
        self.assertTrue(s.blocked_until_settled)
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve(snap())

    def test_settlement_after_the_cutover_counts_its_verified_number(self):
        self.use_account(250)
        now = datetime.now(timezone.utc)
        self.seed(_row(_rid(1), now - 9 * DAY, 8))
        self.repo.note_serpapi_key_first_seen(FP(NEW_KEY), seen_at=now - DAY)
        self.repo.record_serpapi_key_cutover(
            cutover_at=now - DAY, key_fingerprint=FP(NEW_KEY),
            searches_left=250, plan_allowance=250, renewal_date=None,
            checked_at=now.isoformat(), reason=WHY, actor=ADMIN)
        out = admin_ops.settle_reservation(
            self.repo, ADMIN, _rid(1), {"actual_requests": 3, "reason": REASON})
        at = datetime.fromisoformat(out["settlement"]["settled_at"])
        s = self.state(at)
        self.assertEqual((s.used_rolling_168h, s.unsettled_requests), (3, 0))
        self.assertEqual(self.state(at + 7 * DAY).used_rolling_168h, 0)

    def test_settled_before_the_cutover_is_old_usage(self):
        self.seed({**_row(_rid(1), CUT - 9 * DAY, 3, completed=CUT - HOUR),
                   "status": "settled"})
        put_cutover(self.repo)
        self.assertEqual(self.state().used_rolling_168h, 0)

    def test_the_same_key_cannot_be_cut_over_twice(self):
        put_cutover(self.repo)
        self.seed(_row(_rid(1), CUT + HOUR, 8, completed=CUT + HOUR))
        with self.assertRaises(KeyCutoverError) as ctx:
            put_cutover(self.repo, at=CUT + 2 * HOUR)
        self.assertEqual(ctx.exception.code, "key_already_used")
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve(snap())

    def test_cutover_applies_only_to_the_key_it_names(self):
        self.seed(*old_usage())
        put_cutover(self.repo)
        for key in (OLD_KEY, THIRD_KEY, ""):
            with self.subTest(key=key[:3]), \
                    mock.patch.dict(os.environ, {"SERPAPI_API_KEY": key}):
                s = self.state(account=snap())
                self.assertEqual((s.used_cycle, s.daily_total), (400, 0))
                self.assertFalse(s.key_cutover["applied"])

    def test_a_second_rotation_starts_its_own_period(self):
        self.seed(*old_usage())
        put_cutover(self.repo)
        self.seed(_row(_rid(1), CUT + HOUR, 8, completed=CUT + HOUR))
        put_cutover(self.repo, at=CUT + 2 * HOUR, key=THIRD_KEY)
        self.assertEqual(self.state().used_cycle, 408)       # NEW_KEY env
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": THIRD_KEY}):
            self.assertEqual(self.state().used_cycle, 0)
            self.seed(_row(_rid(2), CUT + 3 * HOUR, 2,
                           completed=CUT + 3 * HOUR))
            self.assertEqual(self.state().used_cycle, 2)

    def test_concurrent_reservations_share_the_new_allowance(self):
        put_cutover(self.repo)
        granted = []
        for i in range(4):
            try:
                with spend.ledger_guard(self.repo, prefetch=False):
                    n = spend.reserve_budget(self.repo, now=NOW, want=3,
                                             account=snap())
                    self.seed(_row(_rid(i + 1), NOW, n))
                granted.append(n)
            except spend.SpendCapExceeded:
                granted.append(0)
        self.assertEqual(granted, [3, 3, 2, 0])


class NoCutoverChangesNothing(_Store):

    def test_same_state_as_storage_that_has_no_cutover_support(self):
        self.seed(*old_usage(), _row(_rid(1), NOW - 30 * DAY, 8),
                  _row(_rid(2), NOW - HOUR, 3))

        class Before:
            """Storage as it was: no cutover method at all."""
            list_discovery_jobs_for_budget = staticmethod(
                self.repo.list_discovery_jobs_for_budget)

        for account in (None, snap(), snap(9)):
            for at in (NOW, NOW + 4 * DAY, NOW + 30 * DAY):
                with self.subTest(at=at, account=account):
                    self.assertEqual(
                        self.state(at, account).to_dict(),
                        sb.compute_state(Before(), now=at, account=account,
                                         use_account=False).to_dict())


class RecordingACutover(_Store):

    def setUp(self):
        super().setUp()
        self.seen = datetime.now(timezone.utc)
        self.repo.note_serpapi_key_first_seen(FP(NEW_KEY), seen_at=self.seen)

    def payload(self, **kw):
        at = datetime.now(timezone.utc) - timedelta(minutes=5)
        return {"cutover_at": at.isoformat(), "key_fingerprint": FP(NEW_KEY),
                "reason": WHY, **kw}

    def refuse(self, status, code, payload=None, actor=ADMIN):
        with self.assertRaises(admin_ops.OpError) as ctx:
            admin_ops.record_key_cutover(self.repo, actor,
                                         payload or self.payload())
        self.assertEqual((ctx.exception.status, ctx.exception.code),
                         (status, code))
        self.assertEqual(self.repo.list_serpapi_key_cutovers(), [])
        self.assertEqual(self.audit(), [])
        return str(ctx.exception)

    def audit(self):
        return self.repo.list_admin_audit(action="serpapi.key_cutover")[0]

    def test_records_who_when_why_and_the_verified_count(self):
        self.use_account(250)
        body = self.payload()
        out = admin_ops.record_key_cutover(self.repo, ADMIN, body)["cutover"]
        [row] = self.repo.list_serpapi_key_cutovers()
        self.assertEqual(row, out)
        self.assertEqual(datetime.fromisoformat(row["cutover_at"]),
                         datetime.fromisoformat(body["cutover_at"]))
        for k, v in {"actor_id": ADMIN["user_id"],
                     "actor_email": ADMIN["email"], "reason": WHY,
                     "key_fingerprint": FP(NEW_KEY),
                     "account_searches_left": 250,
                     "account_renewal_date": "2026-12-16"}.items():
            self.assertEqual(row[k], v, k)
        [audit] = self.audit()
        self.assertEqual(audit["actor_email"], ADMIN["email"])
        self.assertEqual(audit["after_state"], row)
        listed = admin_ops.key_cutovers(self.repo)
        self.assertTrue(listed["latest"]["applied"])

    def test_the_key_is_never_stored_logged_or_returned(self):
        self.use_account(250)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("mie.test").info("marker")
            out = admin_ops.record_key_cutover(self.repo, ADMIN,
                                               self.payload())
            seen = [out, admin_ops.key_cutovers(self.repo), self.audit(),
                    sb.usage_report(self.repo), sb.display_summary(self.repo)]
        dump = "\n".join(self.repo._conn.iterdump())
        for text in (json.dumps(seen, default=str), dump,
                     "\n".join(logs.output)):
            self.assertNotIn(NEW_KEY, text)
            self.assertNotIn(NEW_KEY[:16], text)

    def test_refusals_record_nothing(self):
        future = (datetime.now(timezone.utc) + HOUR).isoformat()
        self.use_account(250)
        self.refuse(400, "bad_request", self.payload(reason="short"))
        self.refuse(400, "bad_request", self.payload(cutover_at=None))
        self.refuse(400, "bad_request",
                    self.payload(cutover_at="2026-11-20T08:00:00"))
        self.refuse(400, "invalid_time", self.payload(cutover_at=future))
        self.refuse(403, "forbidden", actor={"user_id": "x"})
        self.refuse(409, "key_mismatch",
                    self.payload(key_fingerprint=FP(OLD_KEY)))
        for body, code, status in (
                (self.payload(key_fingerprint=NEW_KEY), "key_mismatch", 409),
                (self.payload(reason=f"new key {NEW_KEY}"),
                 "invalid_reason", 400)):
            self.assertNotIn(NEW_KEY, self.refuse(status, code, body))
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": ""}):
            self.refuse(409, "no_active_key")

    def test_a_late_cutover_needs_its_own_audited_reason(self):
        self.use_account(250)
        late = self.seen + timedelta(microseconds=1)
        body = self.payload(cutover_at=late.isoformat())
        self.refuse(409, "late_reason_required", body)
        self.refuse(400, "bad_request", {**body, "late_reason": "short"})
        self.refuse(400, "invalid_reason",
                    {**body, "late_reason": f"key {NEW_KEY}"})
        why = "The key was first deployed to a server that ran no searches"
        out = admin_ops.record_key_cutover(
            self.repo, ADMIN, {**body, "late_reason": why})["cutover"]
        self.assertEqual(out["late_reason"], why)
        self.assertEqual(datetime.fromisoformat(out["key_first_seen_at"]),
                         self.seen)
        [audit] = self.audit()
        self.assertEqual(audit["after_state"]["late_reason"], why)

    def test_first_seen_time_itself_is_accepted_and_is_offered(self):
        self.use_account(250)
        seen = admin_ops.key_cutovers(self.repo)["active_key_first_seen_at"]
        out = admin_ops.record_key_cutover(
            self.repo, ADMIN, self.payload(cutover_at=seen))["cutover"]
        self.assertEqual((out["cutover_at"], out["late_reason"]), (seen, None))

    def test_without_evidence_of_activation_a_reason_is_needed(self):
        self.use_account(250)
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": THIRD_KEY}):
            self.refuse(409, "late_reason_required",
                        self.payload(key_fingerprint=FP(THIRD_KEY)))

    def test_first_seen_is_written_once_at_startup(self):
        first = self.repo.serpapi_key_first_seen(FP(NEW_KEY))
        create_app(self.repo)
        self.assertEqual(self.repo.serpapi_key_first_seen(FP(NEW_KEY)), first)
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": THIRD_KEY}):
            create_app(self.repo)
        self.assertIsNotNone(self.repo.serpapi_key_first_seen(FP(THIRD_KEY)))
        with mock.patch.object(type(self.repo), "note_serpapi_key_first_seen",
                               side_effect=RuntimeError("down")):
            create_app(self.repo)            # never blocks startup

    def test_the_database_itself_refuses_an_unexplained_late_cutover(self):
        for seen, late in ((None, None), ("s", None), (None, " ")):
            with self.assertRaises(sqlite3.IntegrityError):
                with self.repo._lock, self.repo._conn:
                    self.repo._conn.execute(
                        "INSERT INTO serpapi_key_cutovers VALUES ('k','t',"
                        "'aaaaaaaaaaaa',1,1,NULL,'t',NULL,'a@b.c','why','t',"
                        "?,?)", (seen, late))

    def test_unverifiable_or_exhausted_key_is_refused(self):
        self.use_account(None)
        self.refuse(503, "account_unverified")
        for left in (0, 5):
            self.use_account(left)
            self.refuse(409, "allowance_exhausted")

    def test_a_cached_count_is_not_accepted_as_verification(self):
        fetcher = self.use_account(250)
        self.assertIsNotNone(sb.account_snapshot())
        fetcher.left = None
        self.refuse(503, "account_unverified")

    def test_failed_audit_rolls_the_cutover_back(self):
        self.use_account(250)
        with mock.patch.object(type(self.repo), "record_admin_audit",
                               side_effect=RuntimeError("audit down")):
            with self.assertRaises(RuntimeError):
                admin_ops.record_key_cutover(self.repo, ADMIN, self.payload())
        self.assertEqual(self.repo.list_serpapi_key_cutovers(), [])

    def test_cutovers_move_forward_only(self):
        put_cutover(self.repo)
        for at in (CUT, CUT - HOUR):
            with self.assertRaises(KeyCutoverError) as ctx:
                put_cutover(self.repo, at=at, key=THIRD_KEY)
            self.assertEqual(ctx.exception.code, "not_after_previous")

    def test_records_are_append_only_and_cannot_hold_a_key(self):
        put_cutover(self.repo)
        for sql in ("UPDATE serpapi_key_cutovers SET reason='x'",
                    "DELETE FROM serpapi_key_cutovers",
                    "UPDATE serpapi_key_first_seen SET first_seen_at='x'",
                    "DELETE FROM serpapi_key_first_seen"):
            with self.assertRaises(sqlite3.DatabaseError) as ctx:
                with self.repo._lock, self.repo._conn:
                    self.repo._conn.execute(sql)
            self.assertIn("append-only", str(ctx.exception))
        for bad in (NEW_KEY, "ABCDEF123456", "xyz"):
            for sql in (
                    "INSERT INTO serpapi_key_cutovers VALUES ('k','t',?,1,1,"
                    "NULL,'t',NULL,'a@b.c','why','t',NULL,'late')",
                    "INSERT INTO serpapi_key_first_seen VALUES (?,'t')"):
                with self.assertRaises(sqlite3.IntegrityError):
                    with self.repo._lock, self.repo._conn:
                        self.repo._conn.execute(sql, (bad,))


class HttpAuthorization(unittest.TestCase):
    PATH = "/api/v1/admin/serpapi/key-cutovers"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.token = "CUTOVER-TEST-AUTOMATION"
        patcher = mock.patch.dict(
            os.environ, {**ENV, "MIE_AUTOMATION_TOKEN": self.token})
        patcher.start()
        self.addCleanup(patcher.stop)
        sb.set_account_fetcher(AccountFetcher(250))
        self.addCleanup(sb.set_account_fetcher, OfflineAccountFetcher())

    def test_admin_only_on_both_servers(self):
        for server in ("fastapi", "stdlib"):
            storage = PersistenceService(
                os.path.join(self._tmp.name, server + ".db"))
            self.addCleanup(storage.close)
            headers = {"anonymous": None, "automation":
                       {"Authorization": f"Bearer {self.token}"}}
            for role in ("label", "admin"):
                _, headers[role] = make_user(
                    storage, f"{role}@cut.org", plan="label",
                    is_admin=role == "admin")
            client = TestClient(create_app(storage),
                                raise_server_exceptions=False)
            body = {"cutover_at": (datetime.now(timezone.utc)
                                   - HOUR).isoformat(),
                    "key_fingerprint": FP(NEW_KEY), "reason": WHY}

            def call(role, method, payload=None):
                if server == "fastapi":
                    r = client.request(method, self.PATH, json=payload,
                                       headers=headers[role] or {})
                    return r.status_code, r.json()
                raw = json.dumps(payload).encode() if payload else None
                return dispatch(storage, method, self.PATH, {}, raw,
                                headers=headers[role])

            for role in ("anonymous", "automation", "label", "admin"):
                with self.subTest(server=server, role=role):
                    for method, payload in (("GET", None), ("POST", body)):
                        status, env = call(role, method, payload)
                        if role == "admin":
                            self.assertEqual(status, 200, env)
                        else:
                            self.assertIn(status, (401, 403))
                    self.assertEqual(
                        [r["actor_email"] for r in
                         storage.list_serpapi_key_cutovers()],
                        ["admin@cut.org"] if role == "admin" else [])
            with self.subTest(server=server, case="repeat"):
                status, env = call("admin", "POST", body)
                self.assertEqual(status, 409, env)


class SqliteUpgrade(unittest.TestCase):
    def test_v22_to_v23_keeps_every_row(self):
        from database import schema
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            conn = _sqlite_at(22, os.path.join(tmp, "v22.db"))
            self.addCleanup(conn.close)
            conn.execute(
                "INSERT INTO discovery_jobs (run_id, organization_type, "
                "config, status, queries_run, started_at) VALUES "
                "('job_1','radio','{}','running',8,'2026-10-31T06:00:00Z')")
            conn.commit()
            before = [tuple(r) for r in
                      conn.execute("SELECT * FROM discovery_jobs")]
            self.assertEqual(schema.apply_migrations(conn), 23)
            self.assertEqual(schema.apply_migrations(conn), 23)
            self.assertEqual([tuple(r) for r in conn.execute(
                "SELECT * FROM discovery_jobs")], before)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM serpapi_key_cutovers").fetchone()[0], 0)
            conn.close()


@unittest.skipUnless(pg_test_dsn(), SKIP_REASON)
class SqlitePostgresParityLive(_LiveDb):
    env = ENV

    def setUp(self):
        super().setUp()
        self.pg = self.open_storage()
        self.lite = PersistenceService(":memory:")
        self.addCleanup(self.lite.close)

    def test_states_and_records_are_identical(self):
        rows = old_usage() + [
            _row(_rid(1), CUT - 50 * DAY, 8),
            _row(_rid(2), CUT - HOUR, 4, completed=CUT),
            _row(_rid(3), CUT + HOUR, 2, completed=CUT + HOUR)]
        for store in (self.pg, self.lite):
            for r in rows:
                store.record_discovery_job(r)
        times = (NOW, NOW + 3 * DAY, NOW + 9 * DAY, NOW + 30 * DAY)

        def same():
            for account in (None, snap(), snap(12)):
                for at in times:
                    with self.subTest(at=at, account=account):
                        a, b = (sb.compute_state(
                            s, now=at, account=account,
                            use_account=False).to_dict()
                            for s in (self.pg, self.lite))
                        for d in (a, b):
                            if d["key_cutover"]:
                                d["key_cutover"].pop("cutover_id")
                        self.assertEqual(a, b)

        same()
        ledger = self.pg.list_discovery_jobs(limit=500)
        a, b = (put_cutover(s) for s in (self.pg, self.lite))
        for record in (a, b):        # the random id and the write time differ
            record.pop("cutover_id"), record.pop("recorded_at")
        self.assertEqual(a, b)
        same()
        s = sb.compute_state(self.pg, now=NOW, use_account=False)
        self.assertEqual((s.used_rolling_168h, s.unsettled_requests),
                         (8 + 4 + 2, 8))
        self.assertEqual(self.pg.list_discovery_jobs(limit=500), ledger)
        for store in (self.pg, self.lite):
            with self.assertRaises(KeyCutoverError) as ctx:
                put_cutover(store, at=CUT + HOUR)
            self.assertEqual(ctx.exception.code, "key_already_used")
            self.assertEqual(len(store.list_serpapi_key_cutovers()), 1)
            self.assertEqual(len(store.list_admin_audit(
                action="serpapi.key_cutover")[0]), 1)

    def test_admin_operation_works_on_postgres(self):
        sb.set_account_fetcher(AccountFetcher(250))
        sb.note_active_key(self.pg)
        sb.note_active_key(self.pg)                      # a restart: no effect
        seen = self.pg.serpapi_key_first_seen(FP(NEW_KEY))
        body = {"cutover_at": datetime.now(timezone.utc).isoformat(),
                "key_fingerprint": FP(NEW_KEY), "reason": WHY}
        with self.assertRaises(admin_ops.OpError) as ctx:
            admin_ops.record_key_cutover(self.pg, ADMIN, body)
        self.assertEqual(ctx.exception.code, "late_reason_required")
        out = admin_ops.record_key_cutover(
            self.pg, ADMIN, {**body, "cutover_at": seen})["cutover"]
        self.assertEqual(self.pg.latest_serpapi_key_cutover(), out)

    def test_postgres_hardening(self):
        import psycopg
        put_cutover(self.pg)
        for sql in ("UPDATE serpapi_key_cutovers SET reason='x'",
                    "DELETE FROM serpapi_key_cutovers",
                    "TRUNCATE serpapi_key_cutovers",
                    "UPDATE serpapi_key_first_seen SET first_seen_at='x'",
                    "DELETE FROM serpapi_key_first_seen",
                    "TRUNCATE serpapi_key_first_seen"):
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self.admin.execute(sql)
        insert = ("INSERT INTO serpapi_key_cutovers VALUES ('k','t',%s,1,1,"
                  "NULL,'t',NULL,'a@b.c','why','t',%s,%s)")
        for values in ((NEW_KEY, None, "late"), ("a" * 12, None, None),
                       ("a" * 12, "s", None), ("a" * 12, None, " ")):
            with self.assertRaises(psycopg.errors.CheckViolation):
                self.admin.execute(insert, values)
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute("INSERT INTO serpapi_key_first_seen "
                               "VALUES (%s,'t')", (NEW_KEY,))
        for table in ("serpapi_key_cutovers", "serpapi_key_first_seen"):
            self.assertTrue(self.admin.execute(
                "SELECT relrowsecurity AS r FROM pg_class WHERE relname=%s",
                (table,)).fetchone()["r"], table)
        for role in ("anon", "authenticated", "service_role"):
            for table in ("serpapi_key_cutovers", "serpapi_key_first_seen"):
                self.assertFalse(self.admin.execute(
                    "SELECT has_table_privilege(%s, %s, "
                    "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE') AS ok",
                    (role, table)).fetchone()["ok"], (role, table))
            self.assertFalse(self.admin.execute(
                "SELECT has_function_privilege(%s, "
                "'mie_serpapi_key_cutovers_append_only()', 'EXECUTE') AS ok",
                (role,)).fetchone()["ok"], role)


if __name__ == "__main__":
    unittest.main()
