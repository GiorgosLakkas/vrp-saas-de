# Sprint 21B — Private PostgreSQL persistence and authenticated load observations

**Operator-reported local screening passed. Not formal acceptance or a production capacity guarantee.**

## Deployment identity and persistence

The local checkout reported revision 91f4e2b0106a7b9ebde6fb916f8bebf0e78fe7ad.
Before database recreation, Docker inspect reported these image identifiers:

- API: sha256:9e2c50a9a1b8c3ccdf8e1fb6d02dc675228562bd9a5c8a46286e2c4144ea0d83
- OSRM: sha256:e1929ae2818226284d7ef007329098a30851c11528ab3712bc9c8d68da78278b
- PostgreSQL: sha256:ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a
- Proxy: sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236

These are observed identifiers, not a fully verified build provenance chain.
The stack was stopped and restarted before load testing without a requested
rebuild; exact image identities were not reprinted after that restart.

On 6 December the API and proxy were stopped and PostgreSQL was force
recreated twice without deleting the named volume. Row counts before
and after were identical: organizations 2, accounts 2, optimization_jobs 1,
optimization_runs 1. Full stack startup and certificate-verified HTTPS
readiness passed. Matching counts do not prove field equality or
disaster recovery.

## Authenticated load — December 8, 2026

Same disposable loopback-only production-mode stack as Sprint 21A,
with original Upper Bavaria graph, required authentication, isolated
workers, durable PostgreSQL jobs and test TLS certificate renewed.
Two synthetic pilot organizations with one-day admin keys (revoked
in script cleanup), deterministic randomly generated Munich positions,
1–4 demand units, 60 seconds service, ceil(stops/10) vans of capacity
50, 30-second solver budget and 1500 iterations. No restrictive
delivery windows. Client time from job POST through completed GET,
including 0.5-second polling, TLS and queue delay. One sequential
submission and two simultaneous submissions per size. Jobs were
not necessarily executed simultaneously. The script did not capture
queue timestamps or explicitly verify post-load HTTPS readiness.
No customer data.

| Stops | Sequential s | Concurrent individual s | Concurrent mean s | Worst s | Informal target s |
|---:|---:|---|---:|---:|---:|
| 25 | 1.881 | 3.530, 1.789 | 2.6595 | 3.530 | 5 |
| 60 | 2.454 | 2.436, 4.251 | 3.3435 | 4.251 | 10 |
| 100 | 2.478 | 2.449, 4.739 | 3.594 | 4.739 | 15 |
| 250 | 6.512 | 12.128, 6.433 | 9.2805 | 12.128 | 30 |

All 12 jobs succeeded, all 1305 synthetic stop assignments (including
repeats) served, zero unassigned, feasible, exact assigned ID equality,
OSRM matrix and geometry, no warnings. All reported solver_mode isolated.
No p95, SLA, sustained capacity or actual customer route quality inference.
Earlier development tests used different request/worker modes and
workloads, so comparisons are descriptive.

Sequential 250-stop phase observations (ms):
matrix 1851.966; solver wall 3548.662 (including startup 898.826 and active
2645.490); route details 7.127; geometry 272.513; pipeline 5680.860;
client 6512. Similar concurrent pipeline durations (~5478–5552 ms)
despite different completion times suggest queueing, not proven by
timestamps. Do not double count nested worker phases.

## Memory observations

Cgroup memory.peak bytes before and after the benchmark:

| Service | Before bytes | After bytes | Limit MiB |
|---|---:|---:|---:|
| API | 270811136 | 380952576 | 2048 |
| OSRM | 680292352 | 747204608 | 1536 |
| PostgreSQL | 69722112 | 81379328 | 512 |
| Proxy | 15527936 | 15589376 | 128 |

All reported memory.events counters (low, high, max, oom, oom_kill,
oom_group_kill, sock_throttled) were zero before and after. Peaks are
cumulative over each cgroup lifetime and may include page cache; not
simultaneous system peaks or a continuous host memory trace.
Post-test docker stats: API 249.9 MiB, OSRM 390.5 MiB, PostgreSQL
59.12 MiB, proxy 10.05 MiB. Host available RAM 4.8 GiB before and
4.7 GiB after, swap used zero at both snapshots. No new infrastructure
purchases reported.

## Next steps and exclusions

Perform a separate native PostgreSQL backup/restore rehearsal against
an isolated empty target, verify content and record measured elapsed
time. Off-host encrypted backups, recovery objectives, interrupted job
handling, sustained representative authenticated workloads, driver and
dispatcher browser acceptance and external trusted HTTPS remain open.
The 19C/20A RAM floor remains unmet. Do not substitute these observations
for campaign.json or waive 19F approval. No public deployment authorized.
Local report reports/sprint21b-load.json remains private; no raw reports,
credentials or customer data committed. This documentation transcribes
operator-provided results, not independently executed tests.
