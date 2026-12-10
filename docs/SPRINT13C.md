# Sprint 13C — Operations runbook

## Monitoring

- GET /live: HTTP 200 if the API responds, no dependency checks.
- GET /ready: HTTP 200 only if solver warm-up, database schema, job
  supervisor and routing checks pass; otherwise 503. Database probe is
  read-only and does not migrate. Development without OSRM is allowed;
  production readiness requires configured and reachable OSRM. The
  existing /health remains compatible with the dispatcher dashboard.
- GET /ops/metrics: exact loopback client and internal Host only.
  Process-local request counts and cumulative response duration by fixed
  category/status class. Not a distributed metrics store or latency
  percentile tracker. Access inside the API container:
  `docker compose exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/ops/metrics').read().decode())"`
  Do not expose this path through a reverse proxy or allow forwarded loopback
  client identities from untrusted clients.
- ROUTEPILOT_OPERATIONS_LOG=1 emits JSON request-event payloads to the
  Uvicorn logger (enabled by Compose). No raw request path, query, client
  IP, headers, body or credentials in these events. Docker disables raw
  Uvicorn access logging, rotates service logs (3 x 10 MiB), and allows
  90 seconds for graceful shutdown. Other library/exception and proxy logs
  still need privacy review. Docker unhealthy status is an alert signal,
  not automatic recovery. No external alerting is configured.

## Backup and restore

Run commands from the repository on a trusted operator machine with the
same database configuration as the running service. PostgreSQL requires
compatible pg_dump/pg_restore clients (16 for the tested PostgreSQL 16
service), explicit host/user/database and supported URL connection options.
Never put customer credentials into shell history, logs or git.

Local SQLite:
```bash
mkdir -m 700 -p backups
python -m app.services.backup backup backups/local-2026-11-25.sqlite
python -m app.services.backup restore-sqlite backups/local-2026-11-25.sqlite backups/restored.sqlite
```
Use DATABASE_PATH pointing at the actual source file (including volume
location if using Docker); do not assume the host default is the container DB.
The SQLite online backup API creates a consistent snapshot and verifies
integrity, foreign keys and supported schema. Destination must not exist.

PostgreSQL (set ROUTEPILOT_DATABASE_URL through your secure environment):
```bash
python -m app.services.backup backup backups/customer-2026-11-25.dump
# Set ROUTEPILOT_RESTORE_DATABASE_URL to a separate, empty, isolated DB.
python -m app.services.backup restore-postgres backups/customer-2026-11-25.dump --confirm-empty-target
```
The operator must create a dedicated empty target, deny all other writers,
and use a trusted archive. Restore refuses existing application objects,
system/template DB names and the configured source database name. It never
issues DROP or --clean. Restore runs in one transaction. PostgreSQL custom
archives omit database roles, ownership and ACLs; reconstruct least-privilege
grants separately. The archive list check is not a full restore verification.
Backup files are mode 0600 and published without replacing existing files.
Keep them encrypted, access-controlled, off-host and outside web roots;
the default backups directory is ignored by Git and Docker build context.

`scripts/encrypted_backup.sh` wraps the commands above with GPG encryption
(public-key via `ROUTEPILOT_BACKUP_GPG_RECIPIENT`, or a weaker symmetric
passphrase fallback) and prints elapsed time, so a backup is encrypted before
it leaves this machine and a drill produces an RPO/RTO number instead of a
guess. It still does not perform off-host transfer (destinations vary per
operator) or the app-level verification below - see Sprint 21C for what it
does and does not establish. `bash scripts/encrypted_backup.sh` with no
arguments prints usage for both the `backup` and `drill` subcommands.

After restoration, independently verify schema, tenant isolation, accounts,
plans and optimization history before switching traffic. Restored credential
digests and sessions may resurrect previously revoked access; revoke/rotate
credentials and invalidate restored sessions according to incident policy.
Restored pending jobs may replay when a durable supervisor starts: inspect
and cancel stale jobs before enabling processing. For driver execution,
follow the isolated recovery and reconciliation gate in [Sprint 16E](SPRINT16E.md)
before restoring network access. A restored terminal report is not evidence
that all post-backup outcomes were recovered. Never run two supervisors
against the same live DB. Never test recovery against the live customer DB.

## Release preflight

```bash
bash scripts/release_stack.sh --check
```
Validates Compose config without changes. For an existing single-instance
stack, only after a successful backup and independent recovery verification:
```bash
bash scripts/release_stack.sh --apply /secure/path/to/verified-backup.dump
```
Builds the API before replacing the existing container, leaves dependencies
and volumes intact, then waits for readiness. The backup argument is an
operator acknowledgement/file check, not proof of source or restore validity.
Use the correct Compose project and environment. No automatic rollback
because database migrations may be forward-only; plan a maintenance window
and explicit recovery strategy. No cloud/TLS provisioning or production
traffic switch is automated.

## Acceptance and outstanding work

CI tests SQLite restore, PostgreSQL native archive restore into a disposable
DB, safe request telemetry, readiness failure, Compose preflight and
container readiness. The upgrade --apply path is not executed by CI.
Schedule encrypted off-site backups and restore drills, configure alerting,
define and measure recovery point/time targets, audit proxy logs and verify
actual TLS deployment before beta. No infrastructure or paid services
were provisioned. No database schema or solver modifications.
