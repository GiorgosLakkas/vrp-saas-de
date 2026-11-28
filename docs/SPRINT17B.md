# Sprint 17B — Advisory event-based timing

Company progress accepts optional include_timing=true; default response and
driver API remain unchanged. The dispatcher requests timing with the same
authorized progress read. No write, schema, solver, GPS or network provider
changes. The snapshot stays immutable.

German pilot convention: the release civil date and shift start are treated
as Europe/Berlin, not the device timezone. Convert the start to UTC and add
elapsed schedule offsets, then present ISO local timestamps with offsets.
Ambiguous/nonexistent DST starts or missing system zoneinfo yield unavailable
timing; no implicit fold. This assumes all customers use the German timezone;
tenant-configured timezones and multi-shift/overnight operations remain open.
Planned times can cross midnight; live indicators are limited to the selected
delivery date and released status. No automatic completion or write-time gate.

Pending stops more than five minutes past planned arrival show an overdue
arrival report, not verified physical lateness. ETA is only for the next
pending stop after a contiguous delivered prefix and only if every remaining
stop is pending. Anchor = most recent delivered stop's server receipt used
as a departure proxy; must be at/after planning start, not future, and at
most 30 minutes old. Add the approved difference between next arrival and
previous departure. If the estimate is already past, suppress it rather
than invent a new time. No estimate before the first report, following an
exception, while arrived but not delivered, after out-of-order reports or
outside the active date. Report delays, waiting, breaks and changing road
conditions can invalidate the estimate; no customer promises, actual arrival,
traffic adjustment, route feasibility or legal certification. The API also
returns signed estimated delay relative to plan and estimated time-window
miss when an explicit latest offset exists. The bilingual UI shows planned
arrival, estimate, missing-report warning and estimated window risk.

Tests cover deterministic timing, DST, cancellation, missing/out-of-order
reports, expired predictions, API opt-in, viewer/tenant/driver access and
snapshot immutability. CI and real browser/device acceptance still required.
Next: explicit exception handling policy before automatic route changes.
