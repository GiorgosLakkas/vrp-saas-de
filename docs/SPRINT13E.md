# Sprint 13E — Private beta acceptance gate

## Automated acceptance

The production acceptance workflow is a disposable stack on a dedicated runner,
not a deployment to customers. It runs real Nginx TLS termination, Uvicorn in
production mode, PostgreSQL, durable isolated workers and real OSRM on the
fictional Munich grid. The API, OSRM and database have no published host ports;
only the proxy binds to 127.0.0.1:8443. Uvicorn trusts the one static proxy IP.
The proxy replaces forwarded IP/proto headers, enforces the expected host,
limits request bodies/connections, and denies public operational metrics.

The test certificate is self-signed and short-lived; Python verifies both the
fixture certificate and hostname, while Chromium bypasses fixture certificate
trust errors for this test only. Never copy this certificate, network layout,
test credentials or proxy configuration directly to a public environment.

The workflow checks readiness, TLS and security headers, direct HTTP/forwarded
proto rejection, hidden docs/internal metrics, oversized request rejection,
login throttling despite spoofed forwarding headers, tenant isolation, viewer
permissions, revocation, durable optimization and the full browser workflow:
sign in, import, save/edit/reopen plans, optimize, export manifests, inspect
jobs and analytics, administer team accounts and sign out. Exported untrusted
text cells beginning with spreadsheet formula markers are prefixed with an
apostrophe. The browser test checks actual manifest contents, not just a click.

A pass is evidence of the synthetic acceptance contract only. It does not
establish a live customer acceptance result, real-road capacity, public TLS
certificate validity, security certification, or legal compliance.

## Private beta release checklist — human sign-off required

| Gate | Evidence required | Owner |
|---|---|---|
| Repository baseline | All regression, PostgreSQL, container and production HTTPS checks green on release revision | Engineering |
| Real road performance | Upper Bavaria workflow artifacts, reviewed outcomes and capacity on intended hardware; longer soak on agreed representative workload | Engineering |
| Data protection | Document controller/processor roles, retention, deletion/export procedure, access and incident process; review applicable GDPR obligations and contracts | Operator/legal |
| Infrastructure | Dedicated HTTPS domain and trusted CA, private backend network, verified proxy trust, restricted DB credentials, dependency/image audit, resource budgets | Operator |
| Recovery | Encrypted off-site backup schedule, separate restore drill, measured recovery point and recovery time targets, credential/session invalidation policy | Operator |
| External services | Approved geocoding and map-tile providers, applicable terms/attribution, data transfers and privacy review; no public demo load | Operator |
| Customer onboarding | Operator creates company/admin, distributes keys securely, confirms dispatchers/viewers and offboarding procedure | Operator |
| Operational trial | Customer-approved representative inputs; compare actual dispatch process, manual route feasibility, exceptions, driver manifests and feedback | Pilot customer |
| Support | Named incident owner, monitored alerts, support contact, maintenance window, rollback/recovery procedure | Operator |
| Launch decision | Explicit owner sign-off of above evidence and accepted residual risks | Operator |

None of the human gates is marked passed by code alone. Record release revision,
date, evidence location, owner and decision in a private operator record.
Never commit customer records, personal addresses, credentials or backup files.

## Pilot operating procedure

1. Provision the isolated customer organization and its administrator using
   the existing CLI. Issue short-lived keys through a secure channel.
2. Run a synthetic dry run before importing approved customer records. Verify
   depot, vehicle capacities, delivery windows, service duration and road
   coverage. Review warnings, unassigned orders, and modeled breaks before
   dispatch. Do not treat fallback estimates as verified driving directions.
3. Save the plan; optimize, review and export the dispatchable manifests.
   Keep a manual contingency process and record any incorrect results.
4. Record operational feedback without embedding customer data in CI reports.
   Compare measured actual mileage with the customer's real baseline, not
   solver initial-construction savings.
5. At pilot close, revoke credentials and agree retention/deletion and backup
   handling with the customer. Existing queued jobs must be reviewed separately.

## Outstanding engineering limits

The real Bavaria workflow must still run and its results must be reviewed.
The current service uses one durable supervisor and process-local limits;
no horizontal HA, distributed rate limiting, automatic off-site backup
service, measured SLA, password recovery or compliance-grade audit exists.
CSV neutralization is defense in depth, not a guarantee across spreadsheet
applications. Dependency transitive locking, external security review,
production observability and actual pilot acceptance remain outstanding.
No customer environment was created, no paid infrastructure provisioned,
and no solver or database schema changes are included.
