# Sprint 16D — Durable delivery execution foundation

Schema 12 adds delivery_events, append-only through the API. No mutable
changes to the approved dispatch snapshot or routing engine. Events are
bound to a released vehicle route and ordered stop sequence, and retain
the assignment ID for reporting attribution. Replacement drivers inherit
the same stop states, not a new pending route.

## Status contract

No event = pending (version 0). From pending, report arrived, delivered,
failed or skipped. From arrived, report delivered, failed or skipped.
Delivered, failed and skipped are terminal in this milestone; no corrections,
reopen, retry delivery or automatic dispatch completion. Failed/skipped
require one of customer_closed, customer_unavailable, refused,
incorrect_address, damaged_goods, access_problem, other. No reason for
arrived/delivered. No free text, proof of delivery, photo, GPS or client
timestamps. Record UTC server receipt time, not verified physical arrival.
Out-of-order stop reporting is allowed for real-world exceptions; it does
not alter the approved sequence. Dates are not a write-time gate; driver
can report any still-released assigned route. Date/time policies and
supervisor corrections require separate decisions.

## API

GET /api/v1/driver/routes/{assignment_id}/progress returns route counts,
current stop states and versions. No other drivers' assignment IDs.

POST /api/v1/driver/routes/{assignment_id}/events accepts stop_sequence,
expected_version, status, reason (nullable), request_key (16–128 URL-safe
characters). Server derives tenant, dispatch, vehicle, order ID, reporting
assignment and timestamp. Returns the appended event. Same key and identical
command replays the original event, even if the stop subsequently advanced;
refresh progress for current state. Same key with different input or stale
version returns 409. Invalid stop/assignment returns 404. Cookie writes
require exact origin, driver bearer or session checked again under tenant
write lock. Revocation/cancellation deny even retries. Already-admitted
in-flight requests may finish; logout is not a remote transaction kill.

GET /api/v1/dispatches/{dispatch_id}/progress returns aggregate counts,
per-route stop states and ordered event history to authenticated company
admin, dispatcher or viewer. Cancelled releases retain reported history.
Resolved counts delivered+failed+skipped; all_resolved does not mean all
delivered or legally completed. Release status remains released/cancelled
until an explicit lifecycle policy is implemented. No dispatcher status
mutation. The browser interfaces below use explicit refreshes; no GPS
or automatic polling.

## Lifecycle and concurrency

One tenant transaction serializes reporting against assignment, cancellation,
credential rotation and suspension. Unique stop version and assignment
request key constraints protect concurrency. At most two events per stop.
Tenant export includes event data (not replay keys); inventory/erasure
include events; dispatch retention cascades through assignments to events.
No separate event retention; cancelled release retention deletes its
associated execution history. Backup/restore must reconcile reported
outcomes before resuming access. No new paid dependencies.

## Driver and dispatcher interfaces (16D continuation)

The mobile manifest loads current stop progress separately after loading the
authorized route; mismatched IDs/stop sequences or a failed read hide the
manifest. Each stop displays the current reported state and UTC server receipt
timestamp, if any. Pending/arrived stops expose only permitted next statuses,
and failed/skipped require a controlled reason. Confirmation identifies the
stop and outcome; final statuses are read-only. Each write uses the current
stop version and a fresh random request key. Controls are hidden while a
report is submitted and revalidated. After acknowledgement, the portal
fetches the current route and progress, never optimistically marks a stop.

If a report or its follow-up read fails or is interrupted, the portal hides
the manifest, shows an unconfirmed-report warning and blocks reporting until
the affected route is reopened and its server state is fetched. No automatic
resubmission or offline queue. The warning is in memory, not persistent across
reloads/sign-out; always check the server state before retrying on any device.
A lost response after commit is reconciled by current stop state/version.
If the affected assignment is unavailable, the driver can explicitly check
it on the server; only a 404 permits acknowledgement that dispatch has been
contacted before clearing the in-memory warning. This is self-attestation,
not proof of reconciliation or authorization to modify the old assignment.

Company dispatch detail now shows reported counts, a resolved progress bar,
per-vehicle current states and read-only event history including exception
reasons and UTC receipt times. Explicit refresh (also when opening, releasing
or cancelling) fetches server data. Cancelled dispatches retain historical
reports. Read-only company viewers can see progress. No GPS, automatic
refresh, dispatcher corrections or automatic dispatch completion.
A resolved stop may be failed/skipped, not necessarily delivered.

API tests cover valid and invalid transitions, reason validation, replay,
stale versions, isolation, reassignment, cancellation, cookie origin and
logout. Cross-backend tests cover concurrent identical and competing
reports, export and cascade retention. Chromium HTTP/HTTPS journeys cover
arrival, delivery, failed-reason validation, a simulated unavailable
response, fresh-read reconciliation, dispatcher counts and retained
cancelled history. CI required before merge. Next: Sprint 16E integrated
acceptance, recovery and operational readiness.
