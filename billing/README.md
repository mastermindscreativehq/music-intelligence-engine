# Billing: current state and provider recommendation

**Status:** no payment provider is integrated. `GET /api/v1/plan` reports
`billing_configured: false`, and plans are changed only by admins in the
Admin Chamber (every change is audited). No live products, prices or webhooks
exist anywhere.

## What exists (provider-independent)

- `billing/plans.py` holds the plan catalog (Starter = `free`, Pro, Label), the
  per-plan request quota and the truthful plan report. Prices come from
  `MIE_PRICE_PRO` / `MIE_PRICE_LABEL`. Until those are set, they show as "to be
  announced".
- `billing/lifecycle.py` holds the subscription state machine. It is
  idempotent per event id, ignores out-of-order events, and allows a grace
  period for failed payments. Downgrades only change `users.plan`, so data is
  never deleted. It is unit-tested in `tests/test_billing_lifecycle.py`.
- `billing/service.py` has `active_provider()`, which returns `None` until an
  adapter is wired.

## Owner decisions needed

1. **Provider.** This depends on where paying customers are:
   - **Stripe** for mostly US, UK or EU customers paying by card. It has
     first-class subscriptions, a hosted Checkout and Customer Portal, and
     signed webhooks (`Stripe-Signature`, HMAC-SHA256 with a timestamp).
     Stripe does not onboard Nigerian businesses directly; that needs a US or UK
     entity, for example through Stripe Atlas.
   - **Paystack** for mostly Nigerian, Ghanaian, Kenyan or South African
     customers (cards, bank transfer, USSD, local currency). It has
     subscriptions through Plans, signed webhooks (`x-paystack-signature`,
     HMAC-SHA512), and a less complete self-serve portal.
   - **Both** for a global audience with an African base: Paystack for local
     currency, Stripe for USD/EUR/GBP. The adapter interface keeps this one
     code path.
   - **Recommendation:** start with one provider in the market where most
     early customers are, and keep the adapter boundary as it is.
2. **Prices** for Pro and Label (monthly and annual), and the currency.
3. **Request quotas.** The placeholder defaults are Pro 5 and Label 20 custom
   discovery requests a month (`MIE_REQUEST_QUOTA_PRO` /
   `MIE_REQUEST_QUOTA_LABEL`).
4. **Grace period** for failed payments. The default is 3 days.

## Architecture once a provider is chosen

- `POST /api/v1/billing/checkout` (session): creates a hosted checkout for the
  signed-in user and returns its URL. The browser never reports success.
- `POST /api/v1/billing/webhook` (public, signature-verified): this is the only
  writer of subscription state. It verifies the signature over the raw body,
  rejects stale timestamps, stores the event id (unique) before applying it,
  maps the payload to `SubscriptionEvent`, calls `apply_event`, and sets
  `users.plan` from `plan_for_user`, writing an audit row.
- `GET /api/v1/billing/portal` (session): a link to the provider's customer
  portal.
- New tables (SQLite and PostgreSQL migrations):
  - `subscriptions`: id, user_id, provider, plan, status, period end,
    past_due_since, last_event_at
  - `billing_events`: provider event id (primary key), type, received_at,
    payload hash
- Env vars: `MIE_BILLING_PROVIDER`, the provider secret key, the webhook
  signing secret, and the price ids per plan. These are never committed and
  never logged.
- Admin plan overrides stay possible and audited. A webhook later re-derives
  the plan, so overrides on paying users should be rare.

Nothing above is activated without explicit owner approval: no live keys, no
live products and no registered webhooks.
