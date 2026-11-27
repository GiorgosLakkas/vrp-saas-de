# Sprint 16B — Driver identity and route assignment foundation

Schema 10 adds a separate driver directory and assignment history. No driver
is a company account or an additional role in the existing account table.
Driver credentials have rd_ prefix, 256-bit randomness, SHA-256 digest and
1–30 day expiration. Only the issue response contains plaintext. One active
credential per driver: issuing a new one invalidates the old one. Revoke
or disable immediately blocks subsequent access. Suspension clears all
driver credential digests/expiry; resuming does not restore them.

## Company management API

Authenticated admins create/list drivers, issue/rotate/revoke credentials
and permanently disable a driver. Dispatchers list the directory and manage
assignments but cannot issue credentials. Viewers cannot access the driver
directory or assignments. Local unauthenticated mode is rejected.

- GET/POST /api/v1/drivers (POST name)
- POST /api/v1/drivers/{id}/credential (days, default 7)
- DELETE /api/v1/drivers/{id}/credential
- POST /api/v1/drivers/{id}/disable
- GET/POST /api/v1/dispatches/{id}/assignments (POST driver_id, vehicle_id, revision)
- POST /api/v1/dispatches/{id}/assignments/{assignment_id}/revoke

Assignments require a released dispatch, matching revision, existing route
and active driver in the same tenant. One active driver per vehicle and one
active vehicle per driver within a dispatch, not a scheduling algorithm.
Exact assignment retry returns the existing record. Revoke then reassign
explicitly; revocation preserves history. Driver disable blocks access but
does not automatically reassign; revoke the old assignment first.
Tenant transaction serializes assignment and credential mutations, including
dispatch cancellation. Limits: 100 drivers total per tenant and 300
historical assignments per release. No automatic allocation or driver deletion.

## Driver read API

GET /api/v1/driver/routes (limit/offset) and GET
/api/v1/driver/routes/{assignment_id} require Authorization: Bearer rd_...
Company keys and browser sessions cannot authenticate. Driver bearer tokens
cannot authenticate to any company API or company login. Route details
contain only assigned vehicle, ordered stops, depot, planned timing,
breaks and navigation links. No full optimization snapshot, other routes,
accounting metrics or settings. Queries scope by both tenant and driver,
nonrevoked assignment and released status, rechecking credential validity
inside the read transaction. Cancellation, unassignment, expiry, rotation,
disable and suspension deny subsequent requests, not copies already viewed.
Lists include any currently released assignment (past or future dates);
date selection and completed execution lifecycle are later milestones.
Rate limiting uses existing tenant read limits. The browser flow uses a separate
HTTP-only driver session, described below. Never put tokens
in URLs, local storage, logs, chat messages or committed files. Deliver
credentials privately. Bearer API clients must use HTTPS except loopback.

## Lifecycle and tests

Driver and assignment inventory/export/erasure integrated; export excludes
credential digests. Cancelled dispatch retention cascades to associated
assignments, no standalone assignment retention. Parent retention count
reports dispatches, not cascading rows. Backup includes new tables;
restore must reconcile credentials and assignments before access resumes.
Tests cover auth separation, rotation/revocation/expiry, isolation,
duplicate assignment, cancellation and suspension/resume; cross-backend
concurrent retry, cascade retention and deletion. New CI must pass.
No solver changes, paid dependencies or native app.

## Browser management and sessions (16B continuation)

Schema 11 adds hashed driver sessions, at most five per driver, expiring
after eight hours or credential expiry, whichever comes first. Session
authorization joins the current credential digest and checks active driver
and organization inside each route-read transaction. Rotation/revoke/disable
and suspension delete sessions transactionally. The cookie is HTTP-only,
SameSite Strict, Secure on HTTPS, scoped to /api/v1/driver; company cookie
cannot authenticate to driver endpoints. Explicit Authorization headers take
precedence and cannot fall back to cookies. Exact origin required for login,
logout and future cookie-authenticated writes. Separate production IP login
budget. The /driver shell has no private HTML data; it loads assigned route
summaries through the authenticated API. No token in local storage or URL.
Logout and refresh supported, no offline cache or full manifest yet.
Revocation takes effect on subsequent requests, not on previously displayed
data; manual refresh required for cancellation/assignment changes.

Admin/dispatcher Drivers / Fahrer dialog: directory; admin-only registration,
issue/rotate (1–30 days), revoke, disable. One-time secret clears on close or
other action. Dispatch detail includes assignment history, active route/driver
selection, assign and explicit revoke. Viewer sees no driver management.
Driver sessions omitted from customer exports, included in erasure and
database backup. Tests cover cookie isolation, rotation, expiry, CSRF,
suspension, cross-backend storage, and actual Chromium sign-in/assignment/
cancellation/logout under HTTP and HTTPS. No solver or paid dependency change.

Next: mobile manifest interface ([16C](SPRINT16C.md)), execution events (16D), end-to-end
acceptance (16E). No tracking or proof of delivery.
