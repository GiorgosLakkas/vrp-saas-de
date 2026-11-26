# Sprint 14A — Commercial plans and usage entitlements

This is an operator-controlled entitlement system, not billing. No payment provider,
prices, invoices, payment methods, automatic renewals or self-service upgrades.

## Initial policy (provisional)

| Plan | Orders per computation | Vehicles | Monthly compute attempts |
|---|---:|---:|---:|
| Pilot | 250 | 30 | 2000 |
| Starter | 60 | 5 | 150 |
| Growth | 150 | 15 | 600 |
| Scale | 250 | 30 | 2000 |

Existing and new organizations receive Pilot by default. Local development is
unmetered within existing API limits. These caps are product-policy placeholders,
not measured real-road capacity promises or final commercial prices.

Schema 7 adds a plan to organizations and one aggregate usage row per company and
UTC calendar month. Back up before migration. Prior run history is not backfilled;
the allowance starts at zero when metering is introduced.

An attempt is one authenticated, valid, within-plan optimization submission
(sync or async) or manual route evaluation, reserved before execution/queue
admission. Runtime failure, cancellation, queue rejection and client retries
still count. Invalid schemas, invalid manual assignments, viewer writes,
oversized plans and exhausted allowances do not consume a unit. Async polling,
job retrieval/cancellation, history, saved drafts and geocoding do not count.
This conservative policy is not suitable as a financial ledger: no refund,
idempotency or success-only invoicing. UTC month is resolved under the tenant lock.
Plan change applies immediately to new submissions, not existing queued work.
Downgrades preserve usage; upgrades do not reset it. No customer-facing plan writes.

## Operator CLI

Using the same configured database as the API:

```bash
python -m app.services.entitlements show ORGANIZATION_ID
python -m app.services.entitlements set-plan ORGANIZATION_ID starter
```

The read-only authenticated GET /api/v1/subscription derives tenant scope from
the authenticated actor; the bilingual Insights panel displays current limits
and allowance on open/refresh. Server controls apply even if the UI is bypassed.
Plan size rejection returns 403; quota exhaustion returns 429. Existing short
window rate limits and technical limits remain independent. Saved draft sizes
are not plan-limited; actual compute admission is enforced.

PostgreSQL locks the organization row for quota reservation and plan changes;
SQLite serializes writes via BEGIN IMMEDIATE. The monthly counter update is
transactional. Tests cover concurrent admission, month rollover, plan changes,
tenant isolation, and sync/memory/durable submission and manual evaluation paths.

## Remaining gates

Real Bavaria benchmark and capacity validation remain outstanding. Pricing,
payment provider selection, subscriptions lifecycle, usage refunds/idempotency,
operator audit trail, data retention/deletion, and commercial release acceptance
are future work. No live payment or infrastructure cost was introduced.
