# Pre-Sprint 16 — Architecture and readiness audit

## Scope and evidence

Source review of main 0aae267e72e35a6a9771fa0e360526bca6ab06bf:
architecture rules, request schemas/matrices, authentication/security,
durable journal and entitlements, saved plans/weekly metadata, browser
dispatch and cost state, data lifecycle, CI and release evidence. This is
a targeted static audit, not a line-by-line solver review, penetration test,
live load measurement, dependency scan, or certified compliance review.
At inspection Sprint 15E was merged and its exact-main CI was running;
Sprint 15D exact-main workflows succeeded. No manual workflow runs were
returned by the Actions API. No actual Bavaria, dependency audit, candidate,
or operator recovery artifact verified in this review.

## Findings and actions

| Priority | Finding | Disposition |
|---|---|---|
| High | Optimize previously checked shape but not finite/nonnegative provider values; evaluate checked finite but not negative. | Shared API validation before solver/evaluation. 502 on invalid matrix. No distance computation in solver. |
| High | Unbounded positive input fields could accept infinity, leading to invalid serialization or numeric results. | Reject nonfinite request numbers across shared planning, routing, profile, geocoding schemas; nonstandard raw JSON validation errors sanitized when not serializable. Extreme finite values still require domain limits. |
| High | Delayed demo/CSV/history/saved-plan reads could replace a newer plan; CSV reused stale scenario fields. | Browser load tickets, revision checks, snapshot of current form; discard superseded response. New load invalidates old result. No automatic merge. |
| Medium | Default vehicle ID used fleet length and could collide after deletion; asynchronous saves could rename newer plan. | Pick first unused ID; guard save completion by identity/revision; invalidate renamed plan. |
| Medium | 350ms polling consumes ~171 reads/minute per active tab against company 300/min read bucket. | Poll at 1s (~60/minute per active tab); still bounded retries, no extra submit. |
| High | No transactional idempotency for POST job submission; usage reserved before queue admission by documented policy. | Open: define retention and tenant-scoped key/body hash, atomic accounting/replay, concurrency and recovery tests. |
| High | Dispatch acknowledgment and plan freshness live in browser only; no persisted approval, driver-specific access, execution identity or revocation of shared manifests. | Sprint 16 prerequisite: server-side release/assignment state and narrow driver authorization. |
| High | Dependency resolution remains floating and actual advisory/road evidence missing. | Run Sprint 15E audits and 15A Bavaria; triage findings before locking. |
| Medium | Monolithic inline dashboard, process-local rate limits and one supervisor per DB. | Incremental module separation, single-instance capacity measurement; avoid premature microservices. |
| Medium | Recurring templates reuse saved order IDs; no holiday exceptions, global customer directory or dated dedupe. | Explicit draft-only behavior retained; not a CRM or automated scheduler. |
| Medium | Cost model assumes uniform inputs, same workload, paid total shift, not cost-optimal routing. | Keep estimates separate from actual telemetry/financial outcomes. |
| High | Actual hosting, backups, monitoring, legal/provider approval and customer sign-off remain unverified. | Human launch gates, not code claims. |

## Sprint 16 recommended sequence

1. **16A — durable dispatch releases**: model immutable approved route
   snapshots with explicit date, organization and vehicle, source run
   identity, safe road provenance, break review, lifecycle and revisions.
   Verify current server-owned input before release; decide API idempotency
   and usage policy. Include storage migration, tenant export/deletion,
   recovery, entitlement and concurrency tests.
2. **16B — driver identity and route-scoped access**: dedicated least-
   privilege credentials/session, no workspace/tenant history access,
   expiry/revocation, explicit assignment. Do not reuse dispatcher token.
3. **16C — mobile-first manifest**: assigned stops, time windows,
   navigation, breaks and progress; no location permission by default.
4. **16D — execution events**: delivered/failed/skipped with controlled
   reason codes, timestamp, idempotency and optimistic concurrency.
   Dispatcher status, manual contingency; no proof-of-delivery images
   or signature capture before privacy review.
5. **16E — acceptance**: mobile viewport, role/tenant isolation, concurrent
   updates, interrupted connectivity, retention/deletion/backup drills,
   representative real road workflow and private pilot sign-off.

No real customer data, paid service, new dependency, solver changes or
schema migration in this audit patch. New regression tests need CI;
browser load race tests currently exercise the predicate, not exhaustive
network interleavings. Browser guards are not authorization boundaries.
Do not release publicly until evidence and human gates pass.
