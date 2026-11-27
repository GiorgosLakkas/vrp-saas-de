# Sprint 15E — Production readiness evidence

## Dispatch review

The exact existing modeled-break advisory is reviewable, not equivalent
to a patched/fallback matrix or an infeasible route. Current complete
feasible OSRM results with only that advisory require a dispatcher to
acknowledge review of safe stopping locations, actual working/driving
times and breaks before enabling navigation, print or CSV. Acknowledgment
resets on a new calculation or plan change. Truncated break data, unknown
warnings, partial service, stale plans and non-road provenance remain
blocked. No claim of legal compliance, no durable approval or API security
boundary. The manual evaluation endpoint now also reports OSRM patch notes.
Customer cost comparisons retain their stricter warning-free requirement.

Bavaria exact-demo strict gate records road-only and road-with-break-review
separately; only that workload accepts the exact advisory, not other warnings
or truncated events. Fictional strict smoke and recovery retain their
warning-free gate. No change to solver, constraints or API response schema.

## Dependency evidence (manual workflow)

After merge and exact-main checks, run **RoutePilot dependency evidence**
on main in GitHub Actions. The workflow builds a disposable image and records
revision, image ID/size/architecture, exact installed Python inventory,
pip inspect metadata, npm lock from the actual frontend build, npm/pip-audit
versions, vulnerability reports and the separately pulled OSRM image digest.
The frontend lock is stored outside the served static directory. Audits
fail the workflow on detected vulnerabilities or tool failures; artifacts
are retained even on failure. No suppressions or automatic fixes.
No secret or production environment needed. Check Actions allowance first.

The image includes test dependencies as before. npm audit includes build-time
dependencies; review reachability and deployment exposure separately.
Audit results are point-in-time, not proof of safety; registry access and
audit services required. Python/npm lock/inventory is evidence of this build,
not an immutable input lock. Future builds can resolve differently. Base OS,
native libraries, image CVEs, optional benchmark solvers, license obligations,
and independent security testing still require review. OSRM digest is a
separate pull, not proof of the actual target graph/container. Pin verified
versions and image digests after reviewing evidence; do not guess versions.

## Operator acceptance record (private, not in Git)

For the same release SHA and target host, record:

| Gate | Evidence | Decision |
|---|---|---|
| CI and candidate | Exact-main five jobs, source archive hash | Pending actual run |
| Dependency review | Audit outputs, triaged findings, resolved locks/digests, licenses, OS image scan | Pending |
| Road and capacity | Bavaria artifacts, 25/60/100/250 workload, first/repeat latency, resource samples | Pending |
| Target sizing | CPU/RAM/disk, graph build peak, concurrent jobs, queue p95, error rates, measured disk growth | Pending |
| Recovery | Encrypted off-site copy, separate restore and measured RPO/RTO, credential/deletion reconciliation | Pending |
| Security/legal/support | Actual TLS/proxy/network, provider/privacy review, incident owner | Pending |
| Customer trial | Representative data, operator signoff, manual fallback | Pending |

Do not turn synthetic smoke into a capacity or SLA promise. Start with
bounded existing Bavaria workload and compare intended host resources;
record worst case and failure/recovery, then agree a longer soak duration,
arrival pattern and acceptance thresholds. No hardware pricing or capacity
claim without measurements.

For recovery, use existing backup CLI in a controlled environment with
explicit source configuration, a new private destination and an isolated
empty target. PostgreSQL needs compatible pg_dump/pg_restore binaries.
Use restore-postgres with ROUTEPILOT_RESTORE_DATABASE_URL and
--confirm-empty-target; SQLite uses restore-sqlite SOURCE DESTINATION.
Never point restored service at production or allow outbound routing or
customer access. Measure elapsed restore, confirm tenant counts and sampled
synthetic scenarios/jobs, reconcile deletions/suspensions/credentials with
operator records, and test readiness before any promotion. Encrypt and
restrict backups; define actual off-site schedule and retention. Existing
synthetic cross-backend restore tests are not a real operational drill.

No new paid service, database migration, deployment or release approval.
Server-side idempotency, cross-tab job recovery, persistent dispatch
authorization, fully locked builds and real-world acceptance remain open.
