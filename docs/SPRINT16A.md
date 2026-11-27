# Sprint 16A — Persistent dispatch release foundation

First backend milestone, authenticated company mode only. Schema 9 introduces
tenant-scoped dispatches with immutable request/response snapshots copied
from trusted optimization history. No solver changes. Source run and scenario
IDs are historical references rather than foreign keys because the existing
history prunes to 25 and drafts can be deleted. The released snapshot survives
both. Approval and cancellation actor IDs reference company accounts.

## API

POST /api/v1/dispatches accepts source_run_id, scenario_id, scenario_revision,
delivery_date (ISO civil date), shift_start (HH:MM), break_reviewed (boolean,
default false), and a caller-generated request_key (16–128 URL-safe chars).
The saved plan must exist at the requested revision and match the normalized
stored optimization request exactly, including scenario name. Save the daily
draft before optimizing. The result must be fully served, feasible, unpatched
OSRM matrix and geometry, with structurally consistent route/stop assignments,
capacity, shifts and no late stops. Only the exact modeled-break advisory
is reviewable after explicit acknowledgment. Missing or truncated break
data and unknown warnings block release. No legal certification; no re-run
of solver or road checks at release. Server-owned result only; arbitrary
client snapshots are rejected.

GET /api/v1/dispatches lists paginated metadata (default 50, max 100);
GET /api/v1/dispatches/{id} reads full snapshot.
POST /api/v1/dispatches/{id}/cancel with revision cancels a released plan
without changing its original snapshot. No editing or deleting via HTTP.
Viewer can read company dispatches, only active admin/dispatcher can create
or cancel. Local unowned mode cannot release. No driver access yet.

Writes serialize against saved-plan edits and company lifecycle.
Same key and identical request replays the existing record (including
cancelled status), even after source pruning; differing input returns 409.
One active dispatch per company per civil date, enforced by a partial unique
index and tenant transaction. Cancel explicitly before creating replacement.
This deliberately prevents overlapping releases but does not support multiple
depots/shifts per day yet. 1000 total releases per tenant until retention.
A retry after operator retention/erasure no longer has an idempotency record.
No automatic dispatch, assignment or job creation.

Date and shift start are explicitly chosen display metadata, not a scheduled
execution time or validated current/future date. Timezone/DST conversion,
date-specific generation linkage and driver-facing time display are later
work. The server verifies saved inputs, not unsaved browser edits or actual
current road conditions. Historical runs matching the current inputs can be
released explicitly; review road freshness. Manual evaluation results are
not eligible until persisted with provenance. No approval of individual
drivers or durable dispatch progress yet.

## Dispatcher interface

Open Dispatches / Disposition in an authenticated workspace. Save the daily
plan before optimization, then explicitly choose its revision and a stored
calculation. Validate and review calls POST /api/v1/dispatches/preview
with scenario_id, scenario_revision and source_run_id; it is read-only and
returns the exact eligible server snapshot plus whether break review is
required. No client-side matching or latest-run inference. Preview is not
authorization: release repeats the checks in a write transaction. Choose
delivery date and planning start, confirm snapshot approval and break review
if required, then release. List pages, inspect snapshots and explicitly
cancel by revision. No release from unsaved current results or local mode.
Viewer sees list and details only. The page retains the same key for
immediate same-command retries; reload or changing commands loses that
in-memory retry key, so inspect existing releases before retrying. One active
date prevents simultaneous duplicates. No driver notification or auto export.
Route details show minutes from planning start, not timezone-resolved ETAs.
The fixture browser smoke saves the budget change before computation and
exercises actual release and cancellation in both HTTP and HTTPS stacks.

## Data lifecycle

Existing tenant inventory/export/erasure and database backup include
dispatches; export omits replay key/hash. Cancelled releases eligible for
operator retention by UTC cancellation date. Released plans protected from
ordinary retention; cancellation requires explicit action. Erasure requires
existing suspended/offline tenant lifecycle. No migration rollback guaranteed.
Use disposable DB in tests and verified backup before real upgrade.

## Validation and next steps

API tests cover tenant/role boundaries, immutable snapshots, exact matching,
warning gating, idempotent replay and cancellation. Cross-backend tests
cover concurrent replay, history pruning, export and retention. CI required.
Next add route-scoped driver authentication and assignments (16B), mobile manifests (16C), execution
events (16D) and full acceptance (16E). No new paid service/dependency.
Optimization POST idempotency remains a separate unresolved issue.
