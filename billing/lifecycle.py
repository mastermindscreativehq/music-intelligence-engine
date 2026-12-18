"""Provider-independent subscription lifecycle (no provider wired yet).

A payment provider adapter (Stripe, Paystack, ...) will translate its own
verified webhook payloads into :class:`SubscriptionEvent` values. This module
decides, from those events alone, what plan a user should have. It never
trusts the browser: only an event built from a signature-verified provider
notification may reach :func:`apply_event`.

Rules
* Idempotent: an event id that was already applied changes nothing.
* Ordered: an event older than the last applied one for that subscription is
  ignored, so a late "payment succeeded" cannot undo a newer cancellation.
* Paid plan only while the subscription is ``active`` or ``trialing``, or
  ``past_due`` within the grace period. Anything else falls back to Starter.
* Downgrades never delete data; they only change ``users.plan``, so Phase 0
  scoping immediately hides records outside the new pool, and exclusive
  assignments stay with their assignee.
* Admin status is independent of billing and never touched here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

PAID_PLANS = ("pro", "label")
ACTIVE_STATUSES = ("active", "trialing")
STATUSES = ("incomplete", "trialing", "active", "past_due", "canceled",
            "unpaid", "expired")
DEFAULT_GRACE = timedelta(days=3)


@dataclass(frozen=True)
class SubscriptionEvent:
    event_id: str
    subscription_id: str
    user_id: str
    plan: str
    status: str
    occurred_at: datetime
    current_period_end: datetime | None = None

    def __post_init__(self):
        if self.plan not in PAID_PLANS:
            raise ValueError("plan must be pro or label")
        if self.status not in STATUSES:
            raise ValueError(f"unknown subscription status {self.status!r}")
        if self.occurred_at.tzinfo is None:
            raise ValueError("occurred_at must be timezone-aware")


@dataclass
class SubscriptionState:
    subscription_id: str
    user_id: str
    plan: str
    status: str
    last_event_at: datetime
    past_due_since: datetime | None = None
    current_period_end: datetime | None = None


@dataclass
class Ledger:
    """In-memory stand-in for the subscriptions and billing_events tables."""
    subscriptions: dict = field(default_factory=dict)
    applied_events: set = field(default_factory=set)


def effective_plan(state: SubscriptionState | None, *, now: datetime,
                   grace: timedelta = DEFAULT_GRACE) -> str:
    """The plan a subscription currently entitles its user to."""
    if state is None:
        return "free"
    if state.status in ACTIVE_STATUSES:
        return state.plan
    if state.status == "past_due" and state.past_due_since is not None \
            and now - state.past_due_since <= grace:
        return state.plan
    return "free"


def apply_event(ledger: Ledger, event: SubscriptionEvent) -> tuple[bool, SubscriptionState]:
    """Apply one verified event; returns ``(changed, state)``."""
    current = ledger.subscriptions.get(event.subscription_id)
    if event.event_id in ledger.applied_events:
        return False, current
    ledger.applied_events.add(event.event_id)
    if current is not None and event.occurred_at <= current.last_event_at:
        return False, current            # out of order: an older notification
    if current is not None and current.user_id != event.user_id:
        raise ValueError("subscription belongs to another user")
    past_due_since = None
    if event.status == "past_due":
        past_due_since = (current.past_due_since if current is not None
                          and current.status == "past_due" else event.occurred_at)
    state = SubscriptionState(
        subscription_id=event.subscription_id, user_id=event.user_id,
        plan=event.plan, status=event.status, last_event_at=event.occurred_at,
        past_due_since=past_due_since,
        current_period_end=event.current_period_end)
    ledger.subscriptions[event.subscription_id] = state
    return True, state


def plan_for_user(ledger: Ledger, user_id: str, *, now: datetime | None = None) -> str:
    """Best plan across the user's subscriptions (Label > Pro > Starter)."""
    now = now or datetime.now(timezone.utc)
    rank = {"free": 0, "pro": 1, "label": 2}
    best = "free"
    for state in ledger.subscriptions.values():
        if state.user_id == user_id:
            plan = effective_plan(state, now=now)
            if rank[plan] > rank[best]:
                best = plan
    return best
