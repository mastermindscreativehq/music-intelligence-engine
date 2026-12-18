"""Provider-independent subscription lifecycle (billing.lifecycle)."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from billing.lifecycle import (
    Ledger, SubscriptionEvent, apply_event, effective_plan, plan_for_user)
from billing.plans import billing_configured

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def ev(n, status, plan="pro", at=0, sub="sub_1", user="u_1"):
    return SubscriptionEvent(event_id=f"evt_{n}", subscription_id=sub, user_id=user,
                             plan=plan, status=status, occurred_at=T0 + timedelta(hours=at))


class Lifecycle(unittest.TestCase):

    def test_creation_and_payment_grant_the_paid_plan(self):
        ledger = Ledger()
        apply_event(ledger, ev(1, "incomplete"))
        self.assertEqual(plan_for_user(ledger, "u_1", now=T0), "free")
        apply_event(ledger, ev(2, "active", at=1))
        self.assertEqual(plan_for_user(ledger, "u_1", now=T0), "pro")

    def test_replayed_event_changes_nothing(self):
        ledger = Ledger()
        changed, _ = apply_event(ledger, ev(1, "active"))
        self.assertTrue(changed)
        apply_event(ledger, ev(2, "canceled", at=2))
        changed, state = apply_event(ledger, ev(1, "active"))
        self.assertFalse(changed)
        self.assertEqual(state.status, "canceled")

    def test_out_of_order_event_cannot_undo_a_cancellation(self):
        ledger = Ledger()
        apply_event(ledger, ev(1, "canceled", at=5))
        changed, _ = apply_event(ledger, ev(2, "active", at=3))
        self.assertFalse(changed)
        self.assertEqual(plan_for_user(ledger, "u_1", now=T0), "free")

    def test_failed_payment_keeps_plan_only_during_grace(self):
        ledger = Ledger()
        apply_event(ledger, ev(1, "active"))
        apply_event(ledger, ev(2, "past_due", at=1))
        apply_event(ledger, ev(3, "past_due", at=30))   # grace starts at first failure
        state = ledger.subscriptions["sub_1"]
        self.assertEqual(effective_plan(state, now=T0 + timedelta(days=2)), "pro")
        self.assertEqual(effective_plan(state, now=T0 + timedelta(days=4)), "free")

    def test_upgrade_downgrade_and_expiry(self):
        ledger = Ledger()
        apply_event(ledger, ev(1, "active", plan="pro"))
        apply_event(ledger, ev(2, "active", plan="label", at=1))
        self.assertEqual(plan_for_user(ledger, "u_1", now=T0), "label")
        apply_event(ledger, ev(3, "active", plan="pro", at=2))
        self.assertEqual(plan_for_user(ledger, "u_1", now=T0), "pro")
        apply_event(ledger, ev(4, "expired", at=3))
        self.assertEqual(plan_for_user(ledger, "u_1", now=T0), "free")

    def test_subscription_cannot_move_to_another_user(self):
        ledger = Ledger()
        apply_event(ledger, ev(1, "active"))
        with self.assertRaises(ValueError):
            apply_event(ledger, ev(2, "active", at=1, user="u_2"))

    def test_invalid_events_are_refused(self):
        with self.assertRaises(ValueError):
            ev(1, "active", plan="free")
        with self.assertRaises(ValueError):
            ev(1, "paid")

    def test_no_provider_means_billing_not_configured(self):
        self.assertFalse(billing_configured())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
