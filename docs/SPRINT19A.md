# Sprint 19A — Explicit booking-to-dispatch allocation

Schema 18 introduces immutable allocation records. Each linked booking can
be allocated once, to a server-derived vehicle and stop sequence. The
release transaction validates the current saved plan and stored calculation,
then checks every planned order ID matching a tenant booking reference
(regardless of booking date). Exact date, open status, all solver-relevant
fields and current booking revision must match. A known reference is not
automatically linked: explicit order_id and booking_revision approval is
required for every match. Unexpected, missing, duplicate or stale links
fail closed. Unmatched ad hoc stops remain supported. Reference collisions
with an unrelated booking must be resolved rather than silently bypassed.

POST /api/v1/dispatches/booking-preview takes source plan/run/revision and
delivery_date, returns server-derived candidates without allocating them.
POST release accepts booking_allocations (list of order_id, booking_revision).
Preview is advisory; release repeats validation under the existing planning
then organization lock and writes release and allocation rows atomically.
Existing empty-link release fingerprints and default legacy snapshot
shapes are preserved. No retroactive linking or inferred fulfillment.

Dashboard offers Review booking allocations after choosing the date,
shows reference, revision, vehicle and sequence, and submits the reviewed
IDs when the dispatcher approves the exact release. Date/shift/source
changes clear the review. Unreviewed matching references are rejected by
the server. The ledger displays allocated bookings and excludes them from
planning copy, edits, cancellation and deletion; the server enforces the
same write fence. No customer name/address added to solver or driver API.

Cancellation does not free allocations. This is deliberately conservative
until Sprint 19B introduces reconciliation. Allocation records retain
dispatch IDs without a dispatch foreign key so historical retention cannot
silently free a booking; insertion is in the same transaction as the release
and tenant-scoped FK to the booking. An archived dispatch can therefore
show null dispatch_status. Allocation records are included in export,
inventory, backups and tenant erasure; no automatic booking deletion.
Old releases without explicit links and ad hoc references are not treated
as proven allocations. Bookings created after a legacy release require
manual reconciliation; do not claim historical deduplication.

Tests cover explicit review, role/tenant boundaries, stale fields, replay,
cancellation, concurrent release, retention fence and erasure. CI,
migration and browser acceptance remain required. No solver changes,
paid services, or automatic fulfillment updates.
