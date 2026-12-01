# Sprint 18E — Customer notification drafts

First customer communication increment: explicit dispatcher approval of
a fixed German or English message based on an immutable terminal driver
event (delivered, failed, skipped). The wording attributes the outcome to
the driver's report, never claims independently verified acceptance, a
retry appointment or a live ETA. No message is sent, no recipient is
selected, no phone/email address is collected, and no external provider,
tracking URL, delivery receipt or send queue is configured.

GET /api/v1/dispatches/{id}/events/{event_id}/notification-preview?language=en
returns an exact server-generated template, version, event ID and internal
order ID. Admin/dispatcher only, current released dispatch, terminal event
and tenant scope. POST /{event_id}/notification-draft under the same events
path requires language, template_version and exact preview message. A
modified or obsolete template fails with 409. One immutable approval per
event, tenant-locked, actor ID and UTC approval time server-derived.
Identical replay returns original record, competing language/text fails
with 409; cancellation fences all previews/approvals. No editable message
or arbitrary personal content persisted. Template version and exact
approved text are retained even if future templates change.

Schema 17 includes tenant/event and actor foreign keys. Company progress
include_notifications=true returns approved drafts; default company and
driver APIs unchanged. Bilingual dashboard exposes preview/confirm buttons
in the terminal event history to authorized dispatchers, displays approved
text with an explicit NOT SENT label, and preserves cancelled historical
records without approval controls. Operator must independently identify the
correct customer and reference before using the text in their approved
external communication channel. A copied booking reference is not a
verified dispatch-to-customer relationship. No automatic communications
or fulfillment linkage. No assertion that any manual communication occurred.

Inventory, export, erasure and dispatch retention include drafts.
Backups contain approvals, not evidence that a customer was contacted.
Test migrations on disposable databases. API tests cover each terminal
status, nonterminal rejection, scope, viewer access, exact template,
replay and cancellation. SQLite/PostgreSQL contract covers concurrent
approval, export and cascade retention. CI and real-browser acceptance
remain required. Actual email/SMS delivery requires contact verification,
privacy/legal review, transport credentials, opt-out where applicable,
delivery tracking, deduplication and operational budget. No paid dependency
or solver changes.
