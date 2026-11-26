# Sprint 14C — Tenant data lifecycle

## Trust and scope

This is a privileged operator CLI, not a customer-facing API or a GDPR
compliance certification. The operator must verify the requesting party,
customer/controller instructions, scope, retention obligations and any legal
hold before exporting or deleting records. A company's export can contain
personal information about employees and delivery recipients. Do not
automatically send a full tenant export to an individual data subject.

No new schema migration is required (schema 8). Operations use the configured
application database; confirm the environment and database before use.

## Inspect and export

```bash
python -m app.services.data_lifecycle inspect ORGANIZATION_ID
python -m app.services.data_lifecycle export ORGANIZATION_ID /secure/customer-export.json
```

Inspect provides scoped record counts, active status and outstanding durable
jobs. Export produces versioned, structured JSON with tenant metadata,
accounts, nonsecret key metadata, fleet profiles, saved planning scenarios,
retained optimization requests/results, retained job snapshots, monthly
usage and company audit. It uses one database snapshot (SQLite read
transaction or PostgreSQL repeatable-read transaction), streams records,
publishes atomically with mode 0600 and refuses overwriting existing files.
It excludes authentication tokens/digests, browser sessions, platform-internal
audit, external provider records and backups. User-entered text and addresses
are not redacted. It is not a complete individual-subject access response
or a restorable database backup.

Use an existing restricted directory on encrypted storage. Plaintext export
files require separate secure transport, access logging, retention and deletion.
File publication does not prove delivery or customer receipt.

## Operational retention

Preview removal of route history and terminal job snapshots strictly before
a UTC calendar date:

```bash
python -m app.services.data_lifecycle retention ORGANIZATION_ID --before YYYY-MM-DD
```

No data is removed unless --apply is present. Invalid or non-UTC timestamps
are retained for manual review. The cutoff must be today or earlier.
Drafts, fleet profiles, monthly usage, credentials and audits remain
untouched. Existing count-based retention (25 runs, 32 terminal jobs) still
applies; this explicit date-based cleanup is additional. No automatic
retention schedule or universal retention duration is assumed.

For application, stop all API instances and other DB writers, allow in-flight
work to drain, and verify a maintenance window:

```bash
python -m app.services.data_lifecycle retention ORGANIZATION_ID --before YYYY-MM-DD --apply --confirm ORGANIZATION_ID --offline-maintenance --actor owner
```

Rechecks eligibility under transaction and records the action in platform
audit. Preview counts may change before application.

## Permanent deletion of live application records

1. Verify authorization and retention/hold requirements. Export if required.
2. Suspend the company using platform_admin; verify keys revoked and queued
   durable jobs cancelled. Wait for running jobs to finish. If a crash left
   stale unfinished jobs, reconcile through normal supervisor recovery
   before stopping the API; never change job status by ad hoc SQL.
3. Stop **all** API instances, workers and other writers. Verify that no
   other process can write to the target database. Inspect again.
4. Run the explicitly confirmed deletion:
   
   ```bash
   python -m app.services.data_lifecycle erase ORGANIZATION_ID --confirm ORGANIZATION_ID --offline-maintenance
   ```

The maintenance command obtains the durable supervisor lease without opening
or recovering its journal. It refuses an active durable supervisor. The
offline flag is an operator attestation, not detection of memory/thread
mode API processes or arbitrary writers. Do not use it while these run.
Deletion requires the company suspended and zero nonterminal durable jobs.
All known tenant tables, including authentication records and both audit
tables, are deleted in foreign-key-safe order within a single transaction.
Unexpected FK references fail and roll back. Other companies and unowned
local records are untouched. The deletion receipt is printed only after
successful commit; store it securely outside the database with restricted
retention. No tenant tombstone is kept in the live database.

## Backups, external systems and restoration

Row deletion is logical erasure from the configured database, not secure
physical wiping of SQLite pages, PostgreSQL MVCC/WAL, replicas, storage
snapshots, old backups, downloaded manifests, local files or external
geocoding/map providers. Apply agreed retention/erasure procedures to each
copy and provider; do not promise immediate erasure of immutable backups.
Maintain protected external deletion receipts separately from backups.
After restoring any older backup to an isolated target, reconcile every
receipt against that target before exposing it to customers:

```bash
python -m app.services.data_lifecycle verify-erased ORGANIZATION_ID
```

If it fails, keep service offline, suspend and reconcile the restored
company and erase it again using the approved deletion workflow. A clean
verification covers only this database and known tables, not all copies.
Restore also requires the credential and pending-job precautions in 13C.

## Acceptance and remaining work

Cross-backend tests cover export scoping/format, exclusion of credentials,
private no-overwrite publication, retention cutoff and dry-run, active
supervisor rejection, suspension and unfinished-job prerequisites,
transaction rollback, deletion verification and preservation of other
tenants and local data. All CI checks must pass before merge.

Still required: approved retention schedule, legal review and DPA,
subprocessor/provider inventory and terms, encrypted backups with
expiry and tested restore/deletion reconciliation, documented data-subject
request and incident processes, actual deployment and customer acceptance.
No live customer data, legal policy, paid provider or public deletion
endpoint was introduced.
