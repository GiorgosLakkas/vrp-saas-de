# Sprint 21A — Private production-mode smoke observations

**Status: operator-reported local smoke passed on 6 December 2026.
Not production deployment approval or formal Sprint 19C/19F acceptance.**

## Configuration and correction

A separate local clone and disposable Compose project
(routepilot-beta-acceptance) reuse the Sprint 13E test HTTPS proxy,
PostgreSQL 16, required authentication, isolated solver workers and durable
job journal. Upper Bavaria is the real regional graph from Sprint 20B,
not the fictional CI graph. The original graph is mounted read-only
at /data, using its original oberbayern.osrm basename and four OSRM threads.
The initial copy/rename configuration failed with missing/broken
routepilot.osrm.fileIndex, repeatedly returning API readiness 503.
Mounting the original graph restored readiness. Exact reason for the
missing/broken file was not independently established.

Local, untracked Compose overlay sets API 2 GiB and four CPU capacity,
OSRM 1.5 GiB and four CPU capacity, PostgreSQL 512 MiB with a named
pilot_pgdata volume, proxy 128 MiB. These are service limits, not peak
measurements or a production resource allocation guarantee. Only the
test HTTPS proxy publishes a loopback port (127.0.0.1:8443); actual
Docker Engine port bindings and Compose config were verified with the
existing production_network.inspect_stack helper.

OSRM image reported:
ghcr.io/project-osrm/osrm-backend@sha256:e1929ae2818226284d7ef007329098a30851c11528ab3712bc9c8d68da78278b.
API image build reported config
sha256:27ba111365a1a1df58b5dc0f4469164f49058235d0809ffa66e7d43473c4c3c3.
PR 68 was merged before the operator cloned main, but the actual local
git rev-parse HEAD output and complete image identities were not supplied.
No exact-release acceptance claim is made.

## Smoke outcomes

The Python standard-library client validated the test TLS certificate
and hostname routepilot.test. It created two synthetic pilot companies
with one-day admin keys using platform_admin, and submitted a two-stop
Munich scenario to /api/v1/optimization-jobs through HTTPS. One van,
capacity 30, demands 3 and 2, max_iterations 1500, budget 30 s.

All 16 reported functional checks passed:

- HTTPS readiness; unauthenticated runs denied; authenticated access.
- Durable job accepted (202) and succeeded; OSRM matrix and geometry;
  two served deliveries, feasible result, no warnings.
- Other company denied access to job (404) and had empty history.
- API recovered after explicit restart; completed job result matched
  the pre-restart result, one optimization history entry remained,
  and cross-company denial remained effective.
- Revoked credentials rejected (401).

Client elapsed job time including polling: 1.861 s.
Both temporary keys were revoked via the operator CLI; synthetic company
and job records remain in the disposable database. No keys are committed.

## Post-restart resource snapshot

| Service | Docker stats memory (MiB) |
|---|---:|
| OSRM | 320.5 |
| API | 97.96 |
| PostgreSQL | 37.25 |
| Nginx | 3.316 |
| Total | 459.026 |

Host usable RAM 6.2 GiB; available 4.7 GiB; swap usage 0 B.
API and PostgreSQL healthy, OSRM and proxy running.
These are post-restart snapshots, not peak or steady-load measurements.

## Remaining gates

The smoke is an operator observation, not an independently executed
CI report. It does not exercise browser or driver journeys, queued
or running job interruption, replacing the database container, recovery
from backup, sustained authenticated load, restrictive delivery constraints,
public HTTPS, production credentials or actual customer acceptance.
The Sprint 19C/20A hardware floor remains unmet. No acceptance gate
is waived, no public exposure is authorized, and no new infrastructure
purchases were reported. The test TLS material and disposable credentials
must never be reused for public deployment.

Next: validate named database volume persistence across a controlled
container replacement, then larger authenticated durable workloads
with peak resource sampling and a separate backup/restore drill.
Record exact local revision and all service image identities before
further capacity claims. Preserve the existing test-only and customer
data restrictions.
