# Sprint 18B — Persistent dated delivery orders

Schema 15 adds a tenant-owned booking ledger, separate from optimization
jobs, drafts and delivery execution. A case-sensitive ASCII reference is
unique per tenant while the record exists. Creation copies the selected
tenant customer's ID, code, name, address, coordinates and default service
duration under the same tenant lock as customer edits/deletion. The historical
customer ID is a snapshot identifier, intentionally not a live foreign key:
customer edits/deletion cannot alter the booked destination. No cross-tenant
customer lookup or client-supplied coordinates are allowed.

GET /api/v1/delivery-orders?delivery_date=YYYY-MM-DD lists a single day.
POST creates; POST /{id} updates open booking date, demand, service,
priority and window offsets with revision; POST /{id}/cancel cancels;
DELETE /{id}?revision=N permanently deletes a cancelled record. No reopening
or replacement of the customer snapshot. Null service on create uses customer
default, on edit retains the booked value. Windows are seconds after shift
start (0–86400), not absolute clock times. Viewer read only, current admin/
dispatcher tenant lock for writes, local/driver mode denied. Caps: 10,000
records per tenant, 250 per date including cancelled records. Duplicate
reference, limit, revision or state conflict returns 409. No automatic retries.

Bilingual dashboard has date filter, booking form, edit, cancel and delete.
Copy open bookings to the current unsaved plan (append only, no duplicate
IDs, maximum 250). Copies only existing solver order fields, invalidates
prior results and preserves unsaved fleet/depot settings. The user must
review date/shift and optimize/save/release separately. Copy is NOT a
reservation, dispatch association or automatic fulfillment; multiple plans
can contain a copied order. Cancelling a booking does not cancel a released
route. Do not interpret open/cancelled as delivered/failed. A controlled
ledger-to-dispatch linkage and fulfillment reconciliation remain future work.

Tenant inventory, export and erasure include bookings. Manual cancelled
record deletion does not erase prior planning snapshots or backups;
operational retention does not automatically purge the booking ledger.
No personal contact fields, paid dependencies or solver changes.
API, browser projection policy and SQLite/PostgreSQL concurrency/export
tests are included; CI and browser/migration acceptance remain required.
