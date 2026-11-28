# Sprint 16E — Dispatch acceptance and recovery

Scope: final integration and operational hardening of the planned Sprint 16
workflow. No new schema, solver, infrastructure or paid dependencies.

## Acceptance evidence to collect on the exact candidate commit

Existing mandatory CI covers regression/benchmark smoke, SQLite/PostgreSQL
storage, container HTTP and production-profile HTTPS using fictional road
fixtures. Sprint 16E extends these checks; do not treat a source change as a
successful run. Require all five PR checks and all main push workflows green.

| Contract | Automated evidence |
| --- | --- |
| Immutable approved route, saved-plan identity, warning gates | test_dispatch, storage backend tests |
| Separate driver and company auth, expiry, rotation, revocation, cookie origin | test_drivers, test_execution, browser smoke |
| Assigned route/date filter, navigation, planned timings, DE/EN | test_driver_manifest, browser smoke |
| Arrival, delivered, failed/skipped, stale versions and replay | test_execution, storage backend tests |
| Duplicate/competing reports | test_storage_backends |
| Report races against cancel, unassign, rotate, suspend | test_storage_backends (both engines) |
| Failure before report commit and acknowledgement lost after real commit | browser_smoke (HTTP and HTTPS) |
| Dispatcher counts, cancelled history and logout | browser_smoke |
| Snapshot, assignment, event and credential recovery | test_operations (SQLite), test_postgres_restore (native archive) |
| Export, retention and erasure | storage backend tests |

Race tests allow the already-admitted report to commit before the cutoff,
or reject it if the cutoff wins. All subsequent writes must be blocked.
They verify final event counts, not scheduler timing. Browser acknowledgement
loss uses a real POST followed by an injected 503; the next read must find
the terminal result and remove the report control without a second event.

## Recovery gate (operator-only; no live customer data in CI)

1. Stop traffic and durable supervisors; restore into a new isolated target
   following SPRINT13C. Keep source and archive unchanged. No other writers.
2. Verify schema/integrity, tenant ownership, immutable released snapshots,
   assignments, current stop counts, history and unresolved/cancelled state.
   Compare against independent incident evidence and the backup timestamp.
   Restored credentials may resurrect keys revoked after the snapshot.
3. For each restored active tenant, use platform_admin with explicit
   operator attribution to suspend while offline. Suspension revokes all
   company keys/sessions and driver credentials/sessions and cancels queued
   jobs. Already suspended tenants must remain inaccessible; inspect their
   state. Review recovered running/cancelling jobs and supervisor fencing.
   Do not resume traffic merely because restore succeeded.
4. Reconcile missing post-backup releases, cancellations, assignments and
   delivery reports with the operator and drivers. Never assume a pending
   stop is undelivered. Do not replay optimization jobs or fabricate events.
   Existing terminal outcomes cannot be edited via the current API; escalate
   inconsistent history. Record the recovery point, missing information and
   the operational decision outside the application in the incident record.
5. Resume only approved tenants while the network is still isolated. Issue
   fresh company keys and driver credentials; verify old ones fail, confirm
   current assignments and only then resume controlled traffic.
6. Recheck readiness, sample route progress and tenant boundaries. Document
   actual RPO/RTO, sign-off and rollback decision. Protect/archive/delete
   temporary restored data according to the approved retention policy.

The disposable restore tests intentionally commit an outcome and revoke a
credential after taking the backup. The restored DB must retain the earlier
arrived event, not magically recover the later delivery. They verify that
old credentials really can be revived by restore, that suspend/resume fences
them, and that an explicitly reconciled report with a newly issued credential
is idempotent. The test uses synthetic facts only. This is not an automated
customer recovery or a measured operational RPO/RTO.

## Outstanding beta gates

- Actual Bavaria OSRM workload and route-freshness evidence; real device,
  accessibility and driver/operator field acceptance. No commercial SLA.
- Offline encrypted off-host backup drill, recovery reconciliation and
  incident procedures in the real deployment environment.
- Customer name/address schema, correction/reopen policy, dispatch completion
  and retention for still-released plans, timezone/DST, multiple daily shifts.
- No location tracking, live ETAs, dynamic reoptimization, POD, offline queue,
  push updates or billing. Unconfirmed-report warnings remain in memory;
  after reload use server state and contact dispatch as appropriate.
- Dependency/license/security review, legal/privacy readiness and deployment
  gates from SPRINT15E. Sprint 16 does not certify real-world beta readiness.

After candidate CI passes, the planned Sprint 16 driver/dispatch foundation
can be considered implemented. Future Sprint 17 live operations requires
separate design and acceptance, not automatic GPS activation.
