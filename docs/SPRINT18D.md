# Sprint 18D — Temporary offline delivery reports

Limited first offline increment, with no service worker, IndexedDB, local
storage of operational data, background sync or server schema changes.
When the currently open and successfully checked route loses browser
connectivity, retain a minimal in-memory snapshot of unresolved stop
identifiers, versions and assignment scope for up to 30 minutes from last
successful check. No coordinates, navigation, customer address or full
manifest. Only while the page is visible and safely stopped; hidden page
clears the snapshot. No offline sign-in, route browsing or authority to
continue a cancelled route. Contact dispatch if instructions are uncertain.

Driver can explicitly queue one terminal outcome per pending/arrived stop,
including reason or optional handoff method. No new arrival-only events.
The queue is tab-memory only, with no optimistic changes to server progress.
Closing/reloading the tab, navigation, pagehide or OS termination loses
unsent records. A beforeunload warning is best-effort, not guaranteed on
mobile. Hidden views retain pending command payloads in memory but hide
their contents. Sign-out/discard requires reconciliation confirmation.
No automatic sending on network return.

Online, sign in as the same driver and explicitly synchronize one queued
report at a time. Fresh authenticated route/progress read checks assignment,
dispatch, vehicle and order identity. Reuse the original expected version
and idempotency key; server validates status, current assignment and access.
Only remove the queued command after a matching event acknowledgement.
Lost acknowledgements can be retried with the same key; conflict,
revocation or uncertainty requires dispatcher reconciliation, never
automatic reassignment or overwritten terminal reports. Server receipt
time is not actual delivery time. Other online delivery reports are
blocked while the queue is pending. No new backend API or solver changes.

Tests: Node policy for expiry, scope, duplicate stop and acknowledgement
matching; actual HTTP/HTTPS browser smoke for offline terminal handoff,
no server state change before sync, reconnect and explicit sync. Existing
uncertain-write and cancellation tests remain. CI and physical mobile
validation still required. Durable offline storage across browser restarts,
offline navigation and verified event-time recording require separate
privacy/device/security design. This is not a full offline PWA.
