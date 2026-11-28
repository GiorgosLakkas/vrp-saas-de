# Sprint 17A — Live reported progress and exception review

This increment reuses the authorized company progress API from Sprint 16D.
It adds an opt-in 15-second refresh for the selected released dispatch and
a dedicated failed/skipped stop list (vehicle, sequence, order, reported
outcome, reason and server receipt time). Both are bilingual. No schema,
solver, new dependency, additional data collection or write API changes.

Live refresh is off by default, scoped to the open dispatch dialog and
visible browser tab, and stopped on selection change, cancellation observed
by the progress API, close or a failed read. A failed read hides prior
progress and requires a successful manual refresh and fresh opt-in.
One automatic request may be in flight at a time. Manual operations take
precedence; responses from superseded views are ignored. Requests have a
10-second timeout in supported modern browsers. Manual refresh remains
available. Polling reads at most four times per minute per enabled tab in
steady state, plus an initial opt-in read. This is not a push service or
a guarantee of freshness during network interruptions. A cancelled release
can still be inspected manually; historical exceptions are not an active
task queue. There is no acknowledgement, reopen or correction API.

## Acceptance
- Node policy tests: opt-in, visibility, role/session context, release
  state, no overlap, error gating and exception projection.
- Browser verification still required: open a released dispatch, turn on
  live refresh, report a failed or skipped stop from an assigned driver,
  observe it without manual refresh, switch releases, close the dialog,
  cancel the release from another session and simulate a failed read.
  Verify English and German labels and that the read-only viewer can
  inspect but cannot change deliveries.
- CI must pass before merge. No production or real-device validation
  claimed by this source change.

## Next
17B: decide operational timezone, date and shift policy, event-based
delay indicators and estimated arrival semantics. Subsequent increments:
explicit exception resolution/correction and safe reoptimization design.
GPS requires a separate privacy/retention/authorization review, driver
notice and controls; it must not be activated automatically. Existing
Bavaria road, security, recovery and customer acceptance gates remain.
