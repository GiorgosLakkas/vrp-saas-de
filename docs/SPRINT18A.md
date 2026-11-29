# Sprint 18A — Customer directory

Schema 14 adds tenant-owned reusable business delivery locations: unique
case-sensitive customer code (ASCII letters/digits/_/-), name, delivery
address, verified latitude/longitude, default service seconds, revision and
timestamps. No person/contact fields, external geocoding, new dependencies
or solver changes. Limit 1,000 entries per tenant; list is bounded by the
directory limit and the bilingual dashboard filters locally.

Authenticated company admin/dispatcher can create, update and permanently
delete; viewer can list. Local/driver mode denied. Writes use the existing
tenant lock and current account role/active checks. Unique codes are
tenant-scoped; revision mismatch and duplicate code return 409. Unknown
or other-tenant IDs return 404. No automatic retry or optimistic mutation.
Failed writes or uncertain acknowledgements require refreshing the directory.

The Customers dialog copies coordinates and service time to a new
unsaved order in the current planning scenario, with explicitly supplied
unique order ID and demand. Priority defaults to zero, windows unspecified.
Existing planner editing, optimization and draft-save workflows remain
authoritative. No customer address/name or ID is added to solver inputs;
the user may choose the business customer code as order ID. Changes and
deletions do not propagate into previously copied orders or historical
snapshots. Copy invalidates old optimization results and preserves current
unsaved depot/fleet configuration via draftSnapshot. No dated order ledger
or customer relationship on manifests yet; Sprint 18B will define that.

Directory is included in company inventory, export, backups and erasure;
operational retention does not automatically delete reusable locations.
Deleting a record is not deletion of historical planning snapshots or
backups. Review customer data handling and retention before pilot use.

API tests cover validation, duplicate codes, role and tenant isolation,
revision conflicts, local-mode denial, limits and unchanged saved plans.
Cross-backend test covers concurrent duplicate creation, export, inventory
and tenant erasure. CI, migration, browser and real business acceptance
required before rollout.
