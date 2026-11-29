# Sprint 17C — Delivery exception decisions

Schema 13 stores a single immutable company follow-up decision per terminal
failed/skipped driver event. The original report, route snapshot and stop
status remain unchanged. This is a first-stage exception disposition, not
a correction/reopen facility or a guarantee of completed follow-up.

POST /api/v1/dispatches/{id}/exceptions/{event_id}/decision takes only
action: retry_planned, customer_contact_required or closed_no_retry.
The first two record operational intent only; no task, contact, order,
notification or retry route is generated. No free text or new personal
data fields. Actor ID and UTC receipt time are server-derived. Company
admin/dispatcher must be active under the same tenant write lock as
cancellation and role changes. Unknown or cross-tenant event is 404;
non-exception or cancelled release is 409. Identical action replay returns
the original decision and actor, competing action returns 409. Replay
after cancellation is rejected. No editing a recorded decision. Actual
correction or completion of follow-up needs separate policy.

Company progress optionally includes exception_decisions=true via the
query parameter include_decisions=true (response key exception_decisions).
Default progress and driver API stay unchanged. The bilingual exception
list displays recorded decisions and timestamps and offers explicit
confirmation buttons to authorized dispatchers; viewers can inspect
only. Failed/uncertain writes require fresh server state; no optimistic
update or automatic resubmission. The UI pauses live refresh for a write.
Cancelled releases retain history without decision controls.

Composite tenant foreign keys enforce ownership. Retention cascades through
events; export, inventory and erasure include decisions. Existing backups
include the table. Restore reconciliation must include any lost decisions;
do not infer a customer was contacted or a retry performed. Test with
disposable databases before production migration. No solver or paid
dependency changes.

API tests cover authorization, replay/conflict, cancelled history and
immutable outcomes. SQLite/PostgreSQL contract test covers competing
decisions, export and cascade retention. CI, actual browser and restore
acceptance remain required. Next: privacy-gated location design.
