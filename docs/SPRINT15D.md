# Sprint 15D — Weekly recurring delivery templates

Saved plans act as reusable delivery-stop and fleet templates. Each saved
order can be assigned any combination of Monday through Sunday. Missing
assignments mean no delivery. Stop IDs, coordinates, demand, service duration,
priority, time windows, depot, fleet and solver configuration are reused.

In Saved plans, save a complete template, choose Weekly schedule, select
days, save the schedule and choose a delivery date. The preview count
updates for the selected date. Load daily draft replaces the active browser
plan only after confirmation; it is unsaved and cannot overwrite its source
via Save changes. Save as new plan if desired, then review orders and run a
new optimization. No automatic calculation, dispatch, calendar event,
background job or persisted generated order. Repeated previews are read-only
and do not accumulate orders. A date with no deliveries cannot be loaded.

## API and storage

POST /api/v1/scenarios/{id}/weekly-schedule takes revision and schedule
(order IDs to unique weekdays 0=Monday..6=Sunday). Empty mapping clears
the schedule. GET /api/v1/scenarios/{id}/delivery-preview takes revision and
delivery_date (ISO date), returns a filtered scenario and metadata.
Tenant isolation and optimistic locking reuse the existing planning storage
and auth. Viewers may read/preview, not save or generate in the UI.
Metadata lives in the existing saved payload under _weekly_schedule, never
passed to the solver; normal detail includes weekly_schedule separately.
Ordinary draft updates preserve surviving IDs' schedules, remove deleted IDs,
and do not implicitly schedule new/renamed IDs. Schedule edits advance the
revision; reload an open draft before updating it if its revision is stale.
Existing tenant export/backup/erasure includes metadata with its parent draft;
no new schema, separate data store, or migration.

## Limits and validation

This is a weekly template, not a customer CRM or global recurring-order
ledger. No holiday exceptions, one-off scheduling, multi-template combining,
customer names/notes, automatic delivery creation, or duplicate protection
for separately saved daily copies. Weekdays use the selected civil date
without timezone conversion; no calendar service. Dates in generated names
are labels, not enforced dispatch dates. Operator must review quantities,
windows, availability and feasibility. Existing 100 saved-plan and 250-stop
limits still apply. Weekly metadata is not a solver constraint. Tests cover
tenant/role isolation, validation, revision conflicts, deterministic preview,
deletion, and cross-backend storage; browser smoke checks daily draft loading.
No paid dependencies. CI and real customer trials remain required.
