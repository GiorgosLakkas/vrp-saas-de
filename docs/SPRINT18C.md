# Sprint 18C — Driver-reported delivery handoff attestation

First proof-of-delivery increment. An authenticated assigned driver can
optionally attest that a delivered stop was handed to a recipient, accepted
at reception, or left at an authorized drop-off. This is the driver's
statement, not independently verified recipient acceptance, signature,
photo, geolocation, parcel count or legal proof. No names, notes, photos,
signatures, customer secrets or new third-party services collected. Do not
claim a customer acknowledged the delivery.

Schema 16 adds delivery_attestations with composite tenant/event foreign
key and cascade deletion. POST /api/v1/driver/routes/{assignment_id}/events
accepts optional handoff_method only for delivered status. Delivery and
attestation commit in one existing tenant-locked transaction. Actor/stop/
server receipt time derive from the original event. Identical replay returns
the same event; changed method including adding/removing one is 409.
No later addition or editing, even after reassignment. Legacy delivery
requests and response shapes without attestation remain unchanged.

Driver progress optionally includes handoff_method per stop, scoped to
the currently assigned vehicle and without prior assignment IDs.
Company progress include_attestations=true returns event_id, method and
stop_sequence; join to the existing event history for receipt time and
attribution. Default API response stays unchanged. Company viewers can
inspect; no company write route. Cancelled dispatch history stays readable
to the authorized company. Driver UI uses explicit method selection and
confirmation, retains uncertain-write recovery, and shows missing
attestations honestly. No linkage to the booking ledger yet.

Company inventory, export, backup and erasure include attestations; existing
dispatch/event retention cascades. Restore reconciliation must not infer
missing handoffs. No new solver or paid dependency. API, concurrent
SQLite/PostgreSQL replay/retention, and browser smoke tests included.
CI, migration, physical driver device and operational acceptance remain
required. Recipient-signed or photographic evidence, secure storage,
retention/consent and verification need a separate product/privacy design.
