"""SerpAPI budget: daily limit, rolling 168-hour window, billing-cycle ceiling.

No network: the Account API is a fake fetcher and SerpAPI search traffic goes
to an in-memory fake web. Nothing reaches SerpAPI.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import unittest
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from crawler.http import FetchResult
from database.service import PersistenceService
from discovery import serpapi_budget as sb
from discovery import spend
from tests._db_safety import OfflineAccountFetcher

FAKE_KEY = "BUDGET-TEST-KEY-NOT-REAL-123"
# Billing cycle in the live account: renews on the 16th (2027-01-16).
MORNING = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
EVENING = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)


def _job(i, started_at, n, org="dj", provider=spend.SPEND_PROVIDER):
    if isinstance(started_at, (date, datetime)) and not isinstance(
            started_at, datetime):
        started_at = f"{started_at.isoformat()}T10:00:00+00:00"
    elif isinstance(started_at, datetime):
        started_at = started_at.isoformat()
    return {"run_id": f"job_{i:024x}", "organization_type": org, "config": {},
            "provider": provider, "status": "completed", "queries_run": n,
            "candidates_found": 0, "records_ingested": 0, "duplicates": 0,
            "failures": 0, "error": None, "started_at": started_at,
            "completed_at": started_at}


class _AccountFetcher:
    def __init__(self, body=None, ok=True):
        self.calls = []
        self.body = body
        self.ok = ok

    def fetch(self, url, timeout=None):
        self.calls.append(url)
        if not self.ok:
            return FetchResult(url=url, status=500, error_kind="http_status",
                               error_message="HTTP 500")
        return FetchResult(url=url, status=200, content_type="application/json",
                           body=self.body, final_url=url)


def _account_body(left=250, plan=250, renewal="2027-01-16", usage=None):
    return json.dumps({
        "account_id": "acc_secret", "api_key": FAKE_KEY,
        "account_email": "owner@example.org", "plan_name": "Free Plan",
        "searches_per_month": plan, "plan_searches_left": left,
        "total_searches_left": left, "extra_credits": 0,
        "this_month_usage": plan - left if usage is None else usage,
        "plan_renewal_date": renewal, "account_rate_limit_per_hour": 250,
    })


def _snap(left=250, plan=250, renewal="2027-01-16"):
    return sb.parse_account_payload(_account_body(left, plan, renewal))


class _Base(unittest.TestCase):
    env: dict = {}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = PersistenceService(os.path.join(self._tmp.name, "b.db"))
        base = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "250",
                "MIE_SERPAPI_BILLING_CYCLE_DAY": "16",
                "MIE_SERPAPI_POOL_RELEASE_HOUR": "18",
                "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "",     # default 8
                "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "",    # default 56
                "MIE_SERPAPI_RESERVE": "0"}
        base.update(self.env)
        self._env = mock.patch.dict(os.environ, base)
        self._env.start()
        sb.set_account_fetcher(OfflineAccountFetcher())
        self._n = 0

    def tearDown(self):
        self._env.stop()
        sb.set_account_fetcher(OfflineAccountFetcher())
        self.repo.close()
        self._tmp.cleanup()

    def seed(self, day, n, org="dj", provider=spend.SPEND_PROVIDER):
        self._n += 1
        self.repo.record_discovery_job(_job(self._n, day, n, org, provider))

    def state(self, now=MORNING, **kw):
        return sb.compute_state(self.repo, now=now, **kw)


# -- allocation ----------------------------------------------------------------

class Allocation(unittest.TestCase):
    def test_equal_split_largest_remainder_fixed_tie_order(self):
        w = {"dj": 1, "industry": 1, "radio": 1}
        self.assertEqual(sb.allocate(8, w), {"dj": 3, "industry": 3, "radio": 2})
        self.assertEqual(sb.allocate(10, w), {"dj": 4, "industry": 3, "radio": 3})
        self.assertEqual(sb.allocate(0, w), {"dj": 0, "industry": 0, "radio": 0})

    def test_weights_are_respected_and_sum_is_exact(self):
        w = {"dj": 2, "industry": 1, "radio": 3}
        for total in range(0, 40):
            self.assertEqual(sum(sb.allocate(total, w).values()), total)
        self.assertEqual(sb.allocate(6, w), {"dj": 2, "industry": 1, "radio": 3})

    def test_all_zero_weights_rejected(self):
        with mock.patch.dict(os.environ, {"MIE_SERPAPI_SHARE_DJ": "0",
                                          "MIE_SERPAPI_SHARE_INDUSTRY": "0",
                                          "MIE_SERPAPI_SHARE_RADIO": "0"}):
            with self.assertRaises(sb.BudgetConfigError):
                sb.weights()


# -- defaults and the daily limit ----------------------------------------------

class DailyLimit(_Base):
    def test_defaults_are_8_per_day_and_56_per_week(self):
        self.assertEqual(sb.daily_cap(), 8)
        self.assertEqual(sb.weekly_budget(), 56)
        self.assertEqual(spend.daily_request_budget(), 8)

    def test_fresh_day_grants_eight(self):
        state = self.state()
        self.assertEqual(state.daily_total, 8)
        self.assertEqual(state.limiting_factor, "daily_limit")
        self.assertEqual(state.allocation, {"dj": 3, "industry": 3, "radio": 2})

    def test_category_floor_before_release_hour(self):
        self.seed(MORNING, 3, "dj")
        self.assertEqual(self.state().available["dj"], 0)
        with self.assertRaises(spend.SpendCapExceeded):
            spend.reserve_budget(self.repo, now=MORNING, category="dj")
        # Radio's share is protected from DJ usage.
        self.assertEqual(spend.reserve_budget(self.repo, now=MORNING,
                                              category="radio"), 2)

    def test_unused_shares_pool_after_release_hour(self):
        self.seed(EVENING, 3, "dj")
        state = self.state(now=EVENING)
        self.assertTrue(state.pooled)
        self.assertEqual(state.available["dj"], 5)

    def test_spent_day_refuses_and_names_the_limit(self):
        self.seed(MORNING, 8, "radio")
        with self.assertRaises(spend.SpendCapExceeded) as ctx:
            spend.reserve_budget(self.repo, now=EVENING, category="dj")
        self.assertIn("rolling 168 hours", str(ctx.exception))

    def test_unused_days_do_not_raise_the_daily_limit(self):
        # A completely idle week still grants only 8 today.
        self.assertEqual(self.state().daily_total, 8)

    def test_other_providers_are_not_counted(self):
        self.seed(MORNING, 9, "radio", provider="other")
        self.assertEqual(self.state().used_today["radio"], 0)

    def test_want_limits_the_reservation(self):
        self.assertEqual(spend.reserve_budget(
            self.repo, now=EVENING, category="radio", want=2), 2)


# -- rolling 7-day window ------------------------------------------------------

class WeeklyWindow(_Base):
    def test_six_full_days_leave_exactly_eight(self):
        for back in range(1, 7):
            self.seed(MORNING.date() - timedelta(days=back), 8)
        state = self.state()
        self.assertEqual(state.weekly_room_now, 8)
        self.assertEqual(state.daily_total, 8)

    def test_window_room_below_daily_limit_wins(self):
        self.seed(MORNING.date() - timedelta(days=2), 52)
        state = self.state()
        self.assertEqual(state.daily_total, 4)
        self.assertEqual(state.limiting_factor, "weekly_window")

    def test_full_week_refuses(self):
        self.seed(MORNING.date() - timedelta(days=6), 56)
        self.assertEqual(self.state().daily_total, 0)
        with self.assertRaises(spend.SpendCapExceeded):
            spend.reserve_budget(self.repo, now=EVENING, category="radio")

    def test_usage_seven_calendar_days_ago_is_still_inside_until_168h(self):
        # Stamped 10:00 seven days ago: 167 hours old at 09:00, so it still
        # counts (the old calendar-day rule dropped it); it leaves at 10:00.
        self.seed(MORNING.date() - timedelta(days=7), 56)
        state = self.state()
        self.assertEqual(state.used_rolling_168h, 56)
        self.assertEqual(state.daily_total, 0)
        self.assertEqual(state.weekly_frees_at,
                         datetime(2026, 12, 20, 10, tzinfo=timezone.utc)
                         .isoformat())
        later = self.state(now=datetime(2026, 12, 20, 10, tzinfo=timezone.utc))
        self.assertEqual(later.used_rolling_168h, 0)
        self.assertEqual(later.daily_total, 8)

    def test_weekly_budget_is_configurable(self):
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "20"}):
            self.seed(MORNING.date() - timedelta(days=1), 15)
            self.assertEqual(self.state().daily_total, 5)

    def test_greedy_spending_never_breaks_any_window(self):
        """Spend every grant for 70 days: no rolling week exceeds 56 and no
        billing cycle exceeds 250, whatever the weekday or month length."""
        day = date(2026, 11, 1)
        spent: dict[date, int] = {}
        events: list[tuple[datetime, int]] = []
        # Alternate late-evening and just-after-midnight spending so 168-hour
        # windows cross UTC midnight (the case the calendar rule let reach 64).
        for i in range(70):
            hour, minute = ((23, 30), (0, 30), (12, 0))[i % 3]
            now = datetime(day.year, day.month, day.day, hour, minute,
                           tzinfo=timezone.utc)
            state = self.state(now=now)
            total = max(0, state.daily_total - sum(state.used_today.values()))
            if total:
                self.seed(now, total, "radio")
                events.append((now, total))
            spent[day] = total
            day += timedelta(days=1)
        days = sorted(spent)
        for i in range(len(days)):
            window = sum(spent[d] for d in days[max(0, i - 6):i + 1])
            self.assertLessEqual(window, 56)
        # Every true 168-hour window (the maximum is attained by a window
        # ending at an event) holds at most 56.
        for end, _n in events:
            inside = sum(n for t, n in events
                         if end - timedelta(hours=168) < t <= end)
            self.assertLessEqual(inside, 56, end)
        for d in days:
            self.assertLessEqual(spent[d], 8)
        cycles: dict[date, int] = {}
        for d, n in spent.items():
            start = sb.billing_cycle(d, cycle_day=16).start
            cycles[start] = cycles.get(start, 0) + n
        self.assertTrue(all(v <= 250 for v in cycles.values()), cycles)


# -- true rolling 168-hour window (fixed clock) --------------------------------

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
H168 = timedelta(hours=168)


class RollingWindow168h(_Base):
    """The window is (t - 168h, t] on UTC timestamps; every grant keeps the
    window total <= 56. Pool released (release hour 0) so category shares do
    not interfere; billing cycle from the 16th with a 250 allowance."""

    env = {"MIE_SERPAPI_POOL_RELEASE_HOUR": "0"}

    def at(self, ts, n, *, completed=True, org="radio", started=None):
        self._n += 1
        start = (started or ts).isoformat()
        self.repo.record_discovery_job({
            "run_id": f"job_{self._n:024x}", "organization_type": org,
            "config": {}, "provider": spend.SPEND_PROVIDER,
            "status": "completed" if completed else "queued",
            "queries_run": n, "candidates_found": 0, "records_ingested": 0,
            "duplicates": 0, "failures": 0, "error": None,
            "started_at": start,
            "completed_at": ts.isoformat() if completed else None})

    def reserve(self, now=NOW, want=None):
        with spend.ledger_guard(self.repo):
            n = spend.reserve_budget(self.repo, now=now, category="radio",
                                     want=want)
            self.at(now, n, completed=False)
        return n

    # -- the boundary itself ---------------------------------------------------

    def test_exactly_168_hours_old_is_outside(self):
        self.at(NOW - H168, 5)
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 0)

    def test_one_microsecond_inside_counts(self):
        self.at(NOW - H168 + timedelta(microseconds=1), 5)
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 5)

    def test_one_second_either_side(self):
        self.at(NOW - H168 - timedelta(seconds=1), 7)     # outside
        self.at(NOW - H168 + timedelta(seconds=1), 3)     # inside
        state = self.state(now=NOW)
        self.assertEqual(state.used_rolling_168h, 3)
        self.assertEqual(state.window_start, (NOW - H168).isoformat())
        self.assertEqual(state.window_end, NOW.isoformat())

    def test_non_utc_timestamps_are_compared_in_utc(self):
        plus2 = timezone(timedelta(hours=2))
        # 168h + 1s old, written with a +02:00 offset: outside.
        self.at((NOW - H168 - timedelta(seconds=1)).astimezone(plus2), 9)
        # 167h old written as "Z": inside.
        self._n += 1
        stamp = (NOW - timedelta(hours=167)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.repo.record_discovery_job(_job(self._n, stamp, 2, "radio")
                                       | {"completed_at": stamp})
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 2)

    # -- 55 -> 56 allowed, 56 -> 57 refused -----------------------------------

    def _fill(self, total):
        """Spread ``total`` over the 6 previous days (never today), all well
        inside the window; the most recent day takes the remainder."""
        base, rest = divmod(total, 6)
        for back in range(1, 7):
            n = base + (rest if back == 1 else 0)
            if n:
                self.at(NOW - timedelta(days=back, hours=1), n)

    def test_55_to_56_is_granted(self):
        self._fill(55)
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 55)
        self.assertEqual(self.reserve(), 1)
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 56)

    def test_a_larger_request_at_55_is_cut_to_1(self):
        self._fill(55)
        self.assertEqual(self.reserve(want=3), 1)
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 56)

    def test_56_to_57_is_refused(self):
        self._fill(56)
        with self.assertRaises(spend.SpendCapExceeded) as ctx:
            self.reserve()
        self.assertIn("rolling 168 hours 56/56", str(ctx.exception))
        self.assertIn("weekly_window", str(ctx.exception))
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 56)

    # -- the calendar rule's 64-search hole is closed ------------------------

    def test_midnight_crossing_window_never_reaches_64(self):
        """8 at 23:30 seven days ago plus 8 on each of the 6 days between
        is 56 inside (t - 168h, t] at 00:30 today. The calendar rule saw only
        48 for 'the previous 6 days' and granted 8 more (64)."""
        today0030 = datetime(2026, 12, 21, 0, 30, tzinfo=timezone.utc)
        self.at(datetime(2026, 12, 14, 23, 30, tzinfo=timezone.utc), 8)
        for d in range(15, 21):
            self.at(datetime(2026, 12, d, 12, 0, tzinfo=timezone.utc), 8)
        state = self.state(now=today0030)
        self.assertEqual(state.used_rolling_168h, 56)
        self.assertEqual(state.daily_total, 0)
        self.assertEqual(state.limiting_factor, "weekly_window")
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve(now=today0030)
        frees = datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc)
        self.assertEqual(state.weekly_frees_at, frees.isoformat())
        # One second before the oldest 8 leave: still refused.
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve(now=frees - timedelta(seconds=1))
        # Exactly 168h after them they are outside: 8 can start.
        self.assertEqual(self.reserve(now=frees), 8)
        # Check every 168-hour window ending at a ledger event.
        events = [(r["completed_at"] or r["started_at"], r["queries_run"])
                  for r in self.repo.list_discovery_jobs(limit=100)]
        for end, _n in events:
            e = sb.parse_utc(end)
            inside = sum(n for t, n in events
                         if e - H168 < sb.parse_utc(t) <= e)
            self.assertLessEqual(inside, 56, end)

    def test_spread_across_seven_dates_and_midnight(self):
        # Stamps either side of UTC midnight on seven calendar dates.
        stamps = []
        for d in range(14, 21):
            stamps.append(datetime(2026, 12, d, 23, 59, 59, tzinfo=timezone.utc))
            stamps.append(datetime(2026, 12, d + 1, 0, 0, 0, tzinfo=timezone.utc))
        for ts in stamps:
            self.at(ts, 2)
        for now in (datetime(2026, 12, 21, 0, 0, 0, tzinfo=timezone.utc),
                    datetime(2026, 12, 21, 23, 59, 58, tzinfo=timezone.utc),
                    datetime(2026, 12, 21, 23, 59, 59, tzinfo=timezone.utc),
                    datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc),
                    datetime(2026, 12, 22, 0, 0, 1, tzinfo=timezone.utc)):
            expected = sum(2 for ts in stamps if now - H168 < ts)
            with self.subTest(now=now):
                self.assertEqual(self.state(now=now).used_rolling_168h,
                                 expected)

    def test_room_frees_during_the_day_as_usage_leaves(self):
        self.at(NOW - H168 + timedelta(hours=2), 50)   # leaves at 14:00
        self.at(NOW - timedelta(hours=3), 6)            # today, 09:00
        self.assertEqual(self.state(now=NOW).available["radio"], 0)
        later = NOW + timedelta(hours=2)
        state = self.state(now=later)
        self.assertEqual(state.used_rolling_168h, 6)
        self.assertEqual(state.available["radio"], 2)  # daily 8 now binds
        self.assertEqual(state.limiting_factor, "daily_limit")

    # -- which timestamp a row uses -------------------------------------------

    def test_completed_runs_stay_until_168h_after_they_finished(self):
        # Started 169h ago, finished 167h ago: a search may have happened
        # 167h ago, so it counts.
        self.at(NOW - timedelta(hours=167), 4,
                started=NOW - timedelta(hours=169))
        # Started 170h ago, finished 168h ago: outside.
        self.at(NOW - H168, 9, started=NOW - timedelta(hours=170))
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 4)

    def test_in_flight_reservations_count(self):
        self.at(NOW - timedelta(hours=30), 5, completed=False)
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 5)

    def test_failed_runs_stay_counted(self):
        self._n += 1
        ts = (NOW - timedelta(hours=5)).isoformat()
        self.repo.record_discovery_job(_job(self._n, ts, 8, "radio")
                                       | {"status": "failed"})
        self.assertEqual(self.state(now=NOW).used_rolling_168h, 8)

    # -- precedence -------------------------------------------------------------

    def test_daily_limit_wins_when_the_window_has_room(self):
        self._fill(10)
        self.at(NOW - timedelta(hours=1), 8)            # today's 8
        state = self.state(now=NOW)
        self.assertEqual(state.weekly_room_now, 56 - 18)
        self.assertEqual(state.limiting_factor, "daily_limit")
        with self.assertRaises(spend.SpendCapExceeded) as ctx:
            self.reserve()
        self.assertIn("limited by daily_limit", str(ctx.exception))

    def test_window_wins_when_below_the_daily_room(self):
        self._fill(52)
        state = self.state(now=NOW)
        self.assertEqual(state.limiting_factor, "weekly_window")
        self.assertEqual(state.available["radio"], 4)
        self.assertEqual(self.reserve(), 4)

    def test_billing_cycle_wins_when_below_both(self):
        # Cycle from the 10th; 249 used on the 11th, older than 168 hours.
        self._env_cycle = mock.patch.dict(
            os.environ, {"MIE_SERPAPI_BILLING_CYCLE_DAY": "10"})
        self._env_cycle.start()
        self.addCleanup(self._env_cycle.stop)
        self.at(datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc), 249)
        state = self.state(now=NOW)
        self.assertEqual(state.cycle_start, "2026-12-10")
        self.assertEqual(state.used_rolling_168h, 0)
        self.assertEqual(state.used_cycle, 249)
        self.assertEqual(state.limiting_factor, "billing_cycle")
        self.assertEqual(self.reserve(want=5), 1)
        with self.assertRaises(spend.SpendCapExceeded):
            self.reserve()

    # -- the admin display matches the reservation calculation ---------------

    def test_display_shows_the_exact_window(self):
        self._fill(56)
        s = sb.display_summary(self.repo, now=NOW)
        state = self.state(now=NOW)
        self.assertEqual(s["weekly"]["used"], state.used_rolling_168h)
        self.assertEqual(s["weekly"]["remaining"], 0)
        self.assertEqual(s["weekly"]["window_hours"], 168)
        self.assertEqual(s["weekly"]["window_start"], (NOW - H168).isoformat())
        self.assertEqual(s["weekly"]["frees_at"], state.weekly_frees_at)
        self.assertEqual(s["remaining_today"], 0)
        self.assertEqual(s["blocked_by"], "weekly_window")
        self.assertEqual(s["blocked_label"], "Rolling 168-hour limit")
        self.assertIn("next search frees up at", s["blocked_message"])
        self.assertNotIn("7-day", s["blocked_message"])
        # The oldest 8 (stamped 6 days + 1 hour ago) leave 168h later.
        frees = NOW - timedelta(days=6, hours=1) + H168
        self.assertEqual(state.weekly_frees_at, frees.isoformat())
        self.assertIn(frees.strftime("%Y-%m-%d %H:%M UTC"), s["blocked_message"])


# -- billing-cycle ceiling -----------------------------------------------------

class BillingCycleCeiling(_Base):
    env = {"MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "100000",
           "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "100"}

    def test_cycle_ceiling_beats_weekly_and_daily(self):
        self.seed(date(2026, 12, 17), 245)
        state = self.state()
        self.assertEqual(state.daily_total, 5)
        self.assertEqual(state.limiting_factor, "billing_cycle")

    def test_cycle_exhausted_refuses(self):
        self.seed(date(2026, 12, 16), 250)
        with self.assertRaises(spend.SpendCapExceeded):
            spend.reserve_budget(self.repo, now=EVENING, category="radio")

    def test_usage_resets_on_the_billing_day_not_the_1st(self):
        self.seed(date(2026, 12, 14), 250)       # previous cycle
        on_15th = self.state(now=datetime(2026, 12, 15, 9, tzinfo=timezone.utc))
        self.assertEqual(on_15th.daily_total, 0)
        self.assertEqual(on_15th.cycle_start, "2026-11-16")
        on_16th = self.state(now=datetime(2026, 12, 16, 9, tzinfo=timezone.utc))
        self.assertEqual(on_16th.cycle_start, "2026-12-16")
        self.assertEqual(on_16th.used_cycle, 0)
        self.assertEqual(on_16th.daily_total, 100)
        # The 1st of the month is NOT a reset.
        self.seed(date(2026, 12, 31), 250)
        jan1 = self.state(now=datetime(2027, 1, 1, 9, tzinfo=timezone.utc))
        self.assertEqual(jan1.daily_total, 0)

    def test_high_weekly_and_daily_settings_cannot_bypass_250(self):
        with mock.patch.dict(os.environ, {
                "MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}):
            # Account plan allowance is the ceiling even with no env budget.
            for back in range(1, 4):
                self.seed(MORNING.date() - timedelta(days=back), 80)
            state = self.state(account=_snap(left=250))
            self.assertEqual(state.cycle_allowance, 250)
            self.assertEqual(state.daily_total, 10)  # 250 - 240

    def test_env_budget_above_plan_uses_the_plan(self):
        with mock.patch.dict(os.environ,
                             {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "1000"}):
            state = self.state(account=_snap())
        self.assertEqual(state.cycle_allowance, 250)
        self.assertEqual(state.source, "env+account")

    def test_account_remaining_is_also_a_ceiling(self):
        state = self.state(account=_snap(left=3))
        self.assertEqual(state.daily_total, 3)

    def test_reserve_is_held_back_from_account_remaining(self):
        with mock.patch.dict(os.environ, {"MIE_SERPAPI_RESERVE": "5"}):
            state = self.state(account=_snap(left=12))
        self.assertEqual(state.daily_total, 7)

    def test_account_room_is_measured_from_start_of_day(self):
        # Today 4 used; SerpAPI now reports 6 left -> 10 at start of day.
        self.seed(MORNING, 4, "radio")
        state = self.state(now=EVENING, account=_snap(left=6))
        self.assertEqual(state.daily_total, 10)
        self.assertEqual(state.available["radio"], 6)


# -- renewal dates ---------------------------------------------------------------

class RenewalDates(unittest.TestCase):
    def test_cycle_from_account_renewal_date(self):
        c = sb.billing_cycle(date(2026, 12, 20), renewal_date="2027-01-16")
        self.assertEqual((c.start, c.end), (date(2026, 12, 16), date(2027, 1, 16)))
        self.assertEqual(c.source, "account_renewal_date")

    def test_renewal_day_starts_a_new_cycle(self):
        c = sb.billing_cycle(date(2027, 1, 16), renewal_date="2027-01-16")
        self.assertEqual((c.start, c.end), (date(2027, 1, 16), date(2027, 2, 16)))

    def test_stale_cached_renewal_rolls_forward(self):
        c = sb.billing_cycle(date(2027, 3, 2), renewal_date="2027-01-16")
        self.assertEqual((c.start, c.end), (date(2027, 2, 16), date(2027, 3, 16)))

    def test_far_future_renewal_rolls_back(self):
        c = sb.billing_cycle(date(2026, 12, 20), renewal_date="2027-03-16")
        self.assertEqual(c.start, date(2026, 12, 16))

    def test_month_end_renewal_is_clamped(self):
        c = sb.billing_cycle(date(2027, 3, 1), renewal_date="2027-03-31")
        self.assertEqual((c.start, c.end), (date(2027, 2, 28), date(2027, 3, 31)))

    def test_env_cycle_day(self):
        self.assertEqual(sb.billing_cycle(date(2026, 12, 20), cycle_day=16).start,
                         date(2026, 12, 16))
        self.assertEqual(sb.billing_cycle(date(2026, 12, 10), cycle_day=16).start,
                         date(2026, 11, 16))
        feb = sb.billing_cycle(date(2027, 2, 28), cycle_day=31)
        self.assertEqual((feb.start, feb.end), (date(2027, 2, 28), date(2027, 3, 31)))

    def test_unknown_renewal_counts_trailing_31_days(self):
        c = sb.billing_cycle(date(2026, 12, 20))
        self.assertEqual(c.start, date(2026, 11, 20))
        self.assertIsNone(c.end)
        self.assertEqual(c.source, "trailing_31_days")

    def test_renewal_date_parsing(self):
        self.assertEqual(_snap().renewal_date, "2027-01-16")
        snap = sb.parse_account_payload(json.dumps(
            {"plan_searches_left": 5, "plan_renewal_date": None}))
        self.assertIsNone(snap.renewal_date)
        snap = sb.parse_account_payload(json.dumps(
            {"plan_searches_left": 5, "plan_renewal_date": "soon"}))
        self.assertIsNone(snap.renewal_date)

    def test_bad_cycle_day_rejected(self):
        with mock.patch.dict(os.environ, {"MIE_SERPAPI_BILLING_CYCLE_DAY": "32"}):
            with self.assertRaises(sb.BudgetConfigError):
                sb.billing_cycle_day()


class RenewalDrivesTheLedger(_Base):
    env = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "",
           "MIE_SERPAPI_BILLING_CYCLE_DAY": "",
           "MIE_SERPAPI_WEEKLY_REQUEST_BUDGET": "100000",
           "MIE_SERPAPI_DAILY_REQUEST_BUDGET": "100"}

    def test_account_renewal_date_sets_the_cycle(self):
        self.seed(date(2026, 12, 12), 200)       # before the 16th: old cycle
        self.seed(date(2026, 12, 17), 30)
        state = self.state(account=_snap(left=220))
        self.assertEqual(state.cycle_source, "account_renewal_date")
        self.assertEqual((state.cycle_start, state.cycle_end),
                         ("2026-12-16", "2027-01-16"))
        self.assertEqual(state.used_cycle, 30)
        self.assertEqual(state.daily_total, 100)

    def test_unknown_renewal_is_conservative(self):
        self.seed(date(2026, 11, 25), 200)       # inside trailing 31 days
        snap = sb.parse_account_payload(json.dumps(
            {"searches_per_month": 250, "plan_searches_left": 250}))
        state = self.state(account=snap)
        self.assertEqual(state.cycle_source, "trailing_31_days")
        self.assertEqual(state.daily_total, 50)
        self.assertTrue(state.notes)


# -- fail closed and the Account API -------------------------------------------

class FailClosed(_Base):
    env = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": ""}

    def test_no_budget_and_no_key_refuses(self):
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": ""}):
            with self.assertRaises(spend.AllowanceUnknown):
                spend.reserve_budget(self.repo, now=MORNING, category="radio")

    def test_account_api_failure_refuses(self):
        fetcher = _AccountFetcher(ok=False)
        sb.set_account_fetcher(fetcher)
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": FAKE_KEY}):
            with self.assertRaises(spend.AllowanceUnknown):
                spend.reserve_budget(self.repo, now=MORNING, category="dj")
        self.assertEqual(len(fetcher.calls), 1)

    def test_unusable_account_payload_refuses(self):
        sb.set_account_fetcher(_AccountFetcher(body=json.dumps({"error": "x"})))
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": FAKE_KEY}):
            with self.assertRaises(spend.AllowanceUnknown):
                sb.compute_state(self.repo, now=MORNING)

    def test_usage_report_never_raises(self):
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": ""}):
            report = sb.usage_report(self.repo, now=MORNING)
        self.assertFalse(report["allowance_known"])


class AccountApi(_Base):
    env = {"MIE_SERPAPI_MONTHLY_REQUEST_BUDGET": "",
           "MIE_SERPAPI_BILLING_CYCLE_DAY": ""}

    def test_account_allowance_drives_the_state(self):
        sb.set_account_fetcher(_AccountFetcher(body=_account_body()))
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": FAKE_KEY}):
            state = self.state()
        self.assertEqual(state.source, "account_api")
        self.assertEqual(state.plan_allowance, 250)
        self.assertEqual(state.cycle_end, "2027-01-16")
        self.assertEqual(state.daily_total, 8)

    def test_parse_is_whitelisted(self):
        snap = _snap(left=210)
        blob = json.dumps(snap.to_dict())
        for secret in (FAKE_KEY, "owner@example.org", "acc_secret"):
            self.assertNotIn(secret, blob)
        self.assertEqual(snap.searches_left, 210)

    def test_key_and_body_never_logged(self):
        sb.set_account_fetcher(_AccountFetcher(ok=False))
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": FAKE_KEY}), \
                self.assertLogs("mie.discovery.serpapi_budget",
                                level=logging.WARNING) as logs:
            sb.account_snapshot(force=True)
        self.assertNotIn(FAKE_KEY, "\n".join(logs.output))

    def test_report_omits_secrets_and_shows_drift(self):
        sb.set_account_fetcher(_AccountFetcher(body=_account_body(left=210)))
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": FAKE_KEY}):
            report = sb.usage_report(self.repo, now=MORNING, check_account=True)
        blob = json.dumps(report, default=str)
        self.assertNotIn(FAKE_KEY, blob)
        self.assertNotIn("owner@example.org", blob)
        self.assertEqual(report["drift"]["serpapi_this_cycle_usage"], 40)

    def test_snapshot_is_cached_and_page_views_never_fetch(self):
        fetcher = _AccountFetcher(body=_account_body())
        sb.set_account_fetcher(fetcher)
        with mock.patch.dict(os.environ, {"SERPAPI_API_KEY": FAKE_KEY}):
            self.assertIsNone(sb.cached_account_snapshot())
            sb.account_snapshot()
            sb.account_snapshot()
            sb.usage_report(self.repo, now=MORNING)    # page view
        self.assertEqual(len(fetcher.calls), 1)
        self.assertIsNotNone(sb.cached_account_snapshot())


# -- cache hits, retries and concurrency (end to end, fake web) -----------------

def _serp_queries(calls):
    return [u for u in calls if "engine=google" in u]


class _LedgerRun(_Base):
    """Runs real radio jobs through ``run_discovery_job`` against a fake web."""
    env = {"MIE_SERPAPI_POOL_RELEASE_HOUR": "0",   # wall-clock independent
           "MIE_SERPAPI_BILLING_CYCLE_DAY": ""}

    def setUp(self):
        super().setUp()
        from tests.test_station_research import SERPAPI_API_KEY_ENV, SERPAPI_KEY
        self._key = mock.patch.dict(os.environ, {SERPAPI_API_KEY_ENV: SERPAPI_KEY})
        self._key.start()
        self.addCleanup(self._key.stop)

    def run_job(self, web):
        from discovery.jobs import run_discovery_job
        return run_discovery_job(self.repo, {"organization_type": "radio",
                                             "query": "community radio",
                                             "limit": 25}, fetcher=web)

    def used_week(self):
        return sb.compute_state(self.repo).used_rolling_168h


class CacheHits(_LedgerRun):
    # A run reserves budget before it knows the cache will serve it, so the
    # day needs room for a second run; the cached run then records 0.
    env = dict(_LedgerRun.env, MIE_SERPAPI_DAILY_REQUEST_BUDGET="20")

    def test_cache_hits_cost_nothing_in_any_window(self):
        from tests.test_station_research import _Web, _station_pages
        first_web = _Web(pages=_station_pages())
        first = self.run_job(first_web)
        live = len(_serp_queries(first_web.calls))
        self.assertGreater(live, 0)
        self.assertEqual(first["queries_run"], live)
        self.assertEqual(self.used_week(), live)

        second_web = _Web(pages=_station_pages())
        second = self.run_job(second_web)
        self.assertEqual(_serp_queries(second_web.calls), [])
        self.assertEqual(second["queries_run"], 0)
        state = sb.compute_state(self.repo)
        self.assertEqual(state.used_rolling_168h, live)
        self.assertEqual(state.used_cycle, live)


class _FlakyWeb:
    """Fake web whose FIRST SerpAPI attempt per query fails (HTTP 503)."""

    def __init__(self):
        from tests.test_station_research import _Web, _station_pages
        self.inner = _Web(pages=_station_pages())
        self.seen: set[str] = set()
        self.calls: list[str] = []

    def fetch(self, url, **kwargs):
        self.calls.append(url)
        if "engine=google" in url:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]
            if q not in self.seen:
                self.seen.add(q)
                return FetchResult(url=url, status=503,
                                   error_kind="http_status",
                                   error_message="HTTP 503")
        return self.inner.fetch(url, **kwargs)


class Retries(_LedgerRun):
    def test_retries_and_failed_attempts_count_against_the_week(self):
        web = _FlakyWeb()
        with mock.patch("time.sleep"):
            report = self.run_job(web)
        attempts = len(_serp_queries(web.calls))
        self.assertGreaterEqual(attempts, 2)
        self.assertEqual(report["queries_run"], attempts)
        self.assertLessEqual(attempts, spend.SEARCH_REQUESTS_PER_RUN)
        self.assertEqual(self.used_week(), attempts)


class Concurrency(_Base):
    env = {"MIE_SERPAPI_POOL_RELEASE_HOUR": "0",
           "MIE_SERPAPI_BILLING_CYCLE_DAY": ""}

    def test_concurrent_reservations_never_overspend(self):
        """Twelve threads race to reserve 2 requests each under the ledger
        guard: the total reserved never exceeds today's limit of 8."""
        from discovery.jobs import _base_report
        granted: list[int] = []
        refused: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(12)
        now = datetime.now(timezone.utc)

        def worker(i):
            barrier.wait()
            try:
                with spend.ledger_guard(self.repo):
                    n = spend.reserve_budget(self.repo, category="radio",
                                             want=2)
                    self.repo.record_discovery_job(_base_report(
                        f"job_{i:024x}", "radio", {}, now.isoformat(),
                        status="queued", queries_run=n))
                with lock:
                    granted.append(n)
            except spend.SpendCapExceeded as exc:
                with lock:
                    refused.append(str(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(granted), 8)
        self.assertEqual(len(granted), 4)
        self.assertEqual(len(refused), 8)
        self.assertEqual(sb.compute_state(self.repo).used_rolling_168h, 8)

    def test_concurrent_reservations_respect_the_week(self):
        from discovery.jobs import _base_report
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        self.seed(yesterday, 53, "dj")
        granted: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(6)

        def worker(i):
            barrier.wait()
            try:
                with spend.ledger_guard(self.repo):
                    n = spend.reserve_budget(self.repo, category="radio")
                    self.repo.record_discovery_job(_base_report(
                        f"job_{100 + i:024x}", "radio", {},
                        datetime.now(timezone.utc).isoformat(),
                        status="queued", queries_run=n))
                with lock:
                    granted.append(n)
            except spend.SpendCapExceeded:
                pass

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(granted), 3)        # 56 - 53
        self.assertEqual(sb.compute_state(self.repo).used_rolling_168h, 56)


class CategoryMapping(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(sb.category_for("dj"), "dj")
        self.assertEqual(sb.category_for("radio"), "radio")
        self.assertEqual(sb.category_for("station"), "radio")
        self.assertEqual(sb.category_for("playlist_curator"), "industry")
        self.assertEqual(sb.category_for(None), "industry")


if __name__ == "__main__":
    unittest.main()
