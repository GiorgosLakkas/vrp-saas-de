# Sprint 18F — Delivery management integration acceptance

## Automated acceptance additions

The existing disposable HTTP/HTTPS Chromium smoke now exercises customer
creation, dated booking creation, subsequent customer edits, booking
snapshot preservation, planning copy, duplicate prevention, cancellation
without silently removing copied orders, and read-only empty directory
access from another company. The planner copy retains booked coordinates,
service duration, demand, priority and shift-relative time windows.

The existing dispatch/driver smoke now commits an offline terminal
attestation while deliberately losing its response, observes the committed
server state, retries the original command and verifies the identical
payload and single terminal event. It also dismisses a notification
preview, approves an exact English draft, verifies NOT SENT wording and
checks the preserved historical draft after dispatch cancellation.

Small hardening changes: reject duplicate references within the incoming
planning-copy batch as well as collisions with existing plan orders;
discard transient customer choices when closing the booking form; display
the next queued report's identity and intended outcome only to the same
driver in a visible online view. No new persistent browser storage or
schema changes.

## Remaining integration and production gates

These tests are additions to the acceptance suite, not evidence that
they have passed. CI, real device and field validation are required.
Existing browser tests use disposable synthetic data, not live customers.
The booking ledger is still separate from releases: order reference
matching is not a trusted fulfillment association. Do not infer completion
or select a communication recipient from it. Establish explicit immutable
booking-to-dispatch linkage, allocation uniqueness, cancellation and
fulfillment reconciliation before promising integrated order fulfillment.

Handoff evidence is a driver attestation, not a recipient signature.
Offline notes are tab-memory only and lost on reload/closure; real mobile
OS suspension and unreliable-network tests remain required. Notification
drafts are not sent; approved contacts, transport, privacy review and
delivery tracking remain separate work. Validate data retention, restore
reconciliation and actual German road coverage before commercial use.
No solver changes, new paid dependency or public-launch claim.

Sprint 18's initial scoped implementation ends after this PR passes and
merges. Sprint 19 should focus on field validation and the remaining
workflow gaps rather than treating implementation coverage as production
readiness.
