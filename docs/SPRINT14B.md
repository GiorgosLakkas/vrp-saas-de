# Sprint 14B — Platform operator and customer lifecycle

## Trust boundary

Platform administration is a host-side CLI using the configured application
database. It is not an HTTP route, a customer role, or a browser console.
Only trusted platform operators with existing host/database access may use it.
Never give a customer shell access or database credentials. Operator labels
are self-declared attribution, not verified identity or tamper-proof audit.
The legacy auth CLI remains for compatibility and testing; use the new
platform CLI for audited provisioning and recovery. Direct DB changes and
legacy auth mutations are not guaranteed to appear in the platform audit.

Schema 8 adds active/suspended state (existing companies remain active)
and an operator audit table. Back up before migration.

## Operations

Run from the repository root with the correct virtual environment and
database configuration, or via the running API container with its database
environment. Check the target environment before mutating it.

```bash
python -m app.services.platform_admin list
python -m app.services.platform_admin --actor owner onboard "Demo Logistics" "Administrator" --plan pilot
python -m app.services.platform_admin show ORGANIZATION_ID
python -m app.services.platform_admin --actor owner set-plan ORGANIZATION_ID growth
python -m app.services.platform_admin audit ORGANIZATION_ID
python -m app.services.platform_admin --actor owner suspend ORGANIZATION_ID
python -m app.services.platform_admin --actor owner resume ORGANIZATION_ID
python -m app.services.platform_admin --actor owner issue-key ORGANIZATION_ID ACCOUNT_ID --days 7
python -m app.services.platform_admin --actor owner create-account ORGANIZATION_ID "Replacement admin" --role admin
python -m app.services.platform_admin --actor owner revoke-key ORGANIZATION_ID ACCOUNT_ID KEY_ID
python -m app.services.platform_admin --actor owner disable-account ORGANIZATION_ID ACCOUNT_ID
```

Onboarding atomically creates the organization, initial admin, expiring
credential and audit records. Output contains a one-time bearer token:
deliver it securely and never commit, log or screenshot it. List uses
keyset pagination (--after, --limit); show provides current plan/usage,
account metadata and outstanding durable job counts, not customer route
payloads or credential hashes. Detail is an operational snapshot, not an
atomic cross-table report; audit returns at most 100 latest entries.
Use the key ID returned at issuance for scoped revocation.
Plan changes retain monthly usage. Disabling an account is irreversible
through this CLI: recover access by provisioning a replacement account
(subject to existing member cap). An operator can disable the last admin,
so confirm a recovery path before doing so.

## Suspension semantics

Suspension atomically marks the organization inactive, revokes all access
keys, clears browser sessions and cancels queued durable jobs (payloads
cleared and normal terminal retention applied). Bearer auth, browser
login/session auth, entitlement admission, team administration and durable
job submission reject suspended organizations. The journal write lock is
acquired before the organization row lock, matching durable job admission.
Company mutations and new operator provisioning serialize on the org row
in PostgreSQL and the write transaction in SQLite.

Already running requests/jobs can finish; no remote kill guarantee.
Memory-mode jobs already admitted can also finish, including queued jobs.
Production requires the durable store. Requests authenticated just before
suspension may still be in flight; this is not an instantaneous distributed
revocation barrier. Any raced session created with a revoked key remains
invalid. Resume does not reactivate old keys or sessions; issue fresh
credentials only for active accounts. Saved data and usage are retained.
Suspension is not GDPR deletion, billing termination or a refund.

## Verification and limitations

Tests exercise both SQLite and PostgreSQL provisioning, rollback, usage
retention, scoped credential operations, audit and durable queue isolation,
plus actual HTTP cookie/bearer authentication rejection and no public
platform endpoint. CI must pass before merge.

No public operator console, MFA, external identity provider, immutable
audit, self-service payments, account reactivation, permanent deletion,
or live deployment was introduced. Real Bavaria/production capacity
validation remains a launch gate.
