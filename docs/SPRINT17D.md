# Sprint 17D — Driver-initiated location check-ins

First controlled GPS increment: one explicit browser check-in while safely
stopped. No watchPosition, background tracking, route history, map-provider
request or new database fields. Default off. Enable only after a documented
privacy/legal review, driver notice and appropriate workplace arrangements,
using ROUTEPILOT_LOCATION_PILOT_ORG set to one approved organization ID.
Authenticated mode required. A browser secure context is required.
Do not treat browser permission or a button click as a legal basis.

The driver must open a currently assigned released route on its Europe/Berlin
delivery date and use a valid browser session. The driver can choose not to
share; delivery reporting remains independent. Each explicit click requests
one fresh device position. Permission denial, hidden page or interrupted
request does not trigger automatic retry. Coordinates are rounded to three
decimal places on the server; reported accuracy includes a rounding allowance.
Reject nonfinite, out-of-range or >1000m sensor accuracy values. Timestamp is
server receipt, not verified actual position. No ETA/reoptimization uses it.

POST /api/v1/driver/routes/{assignment_id}/location accepts latitude,
longitude, accuracy_m; DELETE withdraws the assignment's latest check-in.
Company progress with include_locations=true exposes fresh approximate
positions only to active admins/dispatchers in the opted-in company, with
active assignments and still-valid originating driver sessions.
Revocation, expiry, logout and cancellation prevent subsequent reads (an
already admitted read can race). No driver bearer API sharing, viewer access,
public tracking URL or third-party map link. No position in exports/backups.

Bounded per-process memory, latest value only, 300s visibility TTL, cleanup
every 15s in the application lifespan plus access-time sweep. Expiry removes
the server cache value; open dashboard rows are removed on client-side expiry.
A restart loses check-ins, and multiple API processes are unsupported for
this feature. Do not enable in a scaled deployment. Browser/network/system
memory and any external screenshots are outside the cache guarantee.
Withdrawal requires connectivity; an accepted request can survive a lost
response until withdrawal/expiry. Never log request bodies or location
responses. Do not enable external observability capture of these payloads.

Remaining gates: CI, real mobile permission/denial and visibility tests,
access/expiry/withdrawal drills, privacy and workplace review. Continuous
tracking, off-duty boundaries, map plotting and routing based on location
require separate product and privacy decisions. No solver, paid dependency or
schema changes.
