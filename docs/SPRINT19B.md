# Sprint 19B — Booking lifecycle reconciliation

Schema 19 persists one outcome per explicitly allocated booking. Terminal
driver events (delivered, failed, skipped) capture original event identity,
reason, handoff method and server receipt time in the same transaction.
Arrival alone does not close a booking. Cancellation of a dispatch records
cancelled_unresolved only for allocations without a terminal report; never
infer nondelivery. Tenant locking serializes reports/cancellation. Migration
backfills exact allocation/dispatch/vehicle/sequence/reference matches and
known cancelled dispatches. Already archived historical releases without
evidence stay unknown; no guessed links or fabricated outcomes.

The date-filtered order ledger now shows recorded outcomes, unknowns,
retry ancestry and dispatcher follow-up. The original booking status,
revision, allocation and immutable route snapshot remain unchanged.
Default driver/progress payloads are unchanged. Outcome timestamps mean
server report receipt or cancellation time, not physical delivery time.

POST /api/v1/delivery-orders/{order_id}/follow-up accepts one immutable
dispatcher decision for failed, skipped or cancelled_unresolved bookings:
closed_no_retry (reviewed, not a claim of nondelivery) or retry_created.
Retry requires explicit reviewed and independently verified nondelivery
confirmation, later date and new unique reference. Copies the original
historical destination and planning fields into one open child booking.
No automatic dispatch, contact or change to the original outcome. Review
the copied delivery constraints before release; a confirmed cancellation
of dispatch is not confirmation of nondelivery. Delivered and missing
historical outcomes cannot be retried through this endpoint. Same request
replays original decision; a competing decision conflicts. Child may be
edited/cancelled before allocation but not physically deleted; parent
history remains retained. Each new allocated child can have its own
follow-up. No reassignment or automatic unlocking.

Both tables included in inventory, export, backup and tenant erasure.
Outcome event IDs intentionally survive dispatch retention without a
foreign key to a deleted event. They are provenance references, not
independent recipient proof. Retention for long-lived booking history
requires operator/privacy review. No external dependencies or solver
changes.

API tests cover all terminal states, cancellation before terminal report,
tenant and role boundaries, replay, explicit retry verification, historical
customer deletion, and immutable history. SQLite/PostgreSQL contract tests
cover competing retries, retention and erasure. Migration, CI, browser
and actual field acceptance remain required. No claim that a real
delivery was independently verified.
