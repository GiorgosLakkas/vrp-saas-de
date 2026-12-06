# Sprint 20B — Regional low-memory hardware observations

**Status: development screening completed (operator-reported, 6 December 2026).
Not formal pilot acceptance, a production capacity guarantee, or launch approval.**

## Hardware and test setup

Huawei MateBook D14, NBLK-WAX9X, AMD Ryzen 5 3500U, 8 logical CPUs,
8 GB installed DDR4 (2 x 4 GB reported by firmware, 2400 MT/s configured),
6.2 GiB Linux usable memory, 4 GiB swap, native Linux
(systemd-detect-virt: none). Docker reported 6,659,055,616 bytes of RAM;
Compose 2.40.3+ds1-0ubuntu1. Initial free filesystem space: 173 GiB.

The original Sprint 19C/20A acceptance floor of 7,000 MiB total Linux
and Docker RAM is not met. The following manual diagnostic did not run
or pass that formal campaign. No thresholds, production runtime, solver,
schema or dependencies were changed.

Both datasets were downloaded from Geofabrik; OSM timestamp reported by
extractor: 2026-12-05T21:22:02Z. OSRM was run from the local
ghcr.io/project-osrm/osrm-backend:latest image; the Bremen pull reported
sha256:e1929ae2818226284d7ef007329098a30851c11528ab3712bc9c8d68da78278b.
Exact digest was not independently rechecked for Upper Bavaria. API image
vrp-saas-de-api:latest reported application version 0.1.0; exact source
revision and image ID were not recorded. No production pin is established.

Dedicated regional directories and private Docker networks, loopback-only
ports 5000 and 8001, disposable SQLite database in the API container,
local authentication mode, thread worker, memory job store, synchronous
POST /api/v1/optimize. No customer data. Bremen preprocessing used
3 GiB RAM / 4 GiB RAM+swap container limits; Upper Bavaria preprocessing
used 4 GiB / 5 GiB and four extraction threads. Upper Bavaria runtime
containers each had 3 GiB memory and four logical CPUs of capacity.
These limits are not host-wide reservations or a proven safe production
allocation.

## Road graph observations

| Measurement | Bremen | Upper Bavaria |
|---|---:|---:|
| PBF download (MiB, displayed) | 20.31 | 249.1 |
| Raw OSM nodes | 1,669,327 | 23,097,447 |
| Edge-expanded graph edges | 197,758 | 2,665,248 |
| Extraction wall time, log timestamps (approx.) | 8 s | 115 s |
| Extractor reported peak bytes | 274,419,712 | 1,903,534,080 |
| Total regional directory size | Not recorded | 744M (du -sh) |
| Route request | Ok | Ok |

Bremen partition/customize peak reported bytes: 42,819,584 and
33,800,192. Upper Bavaria partition/customize completed sufficiently
to serve the graph; their peak memory and durations were not supplied.
Munich positive route returned 4,296 m / 548.2 s. A Berlin route request
against Upper Bavaria with 1,000 m snap radiuses returned NoSegment.
That is an OSRM-level negative test, not a full application fallback
test. Health and readiness passed in both test installations; the
existing nearest health probe alone does not establish coverage.

## Optimization measurements

The operator generated synthetic road-snapped locations in small city
bounding boxes, with deterministic random seeds, generous vehicle
capacity (50 units per van, ceil(stops/10) vans), 60 s stop service,
1500 max iterations, no restrictive delivery windows. Sequential demand
was two units per stop; concurrent demand was randomly 1–4 units.
The sequential Bremen budget was 15 s; Munich budgets were 30 s.
Client elapsed time was measured with Python perf_counter around a
loopback HTTP request and JSON decoding; not browser, TLS, or
end-to-end dispatch latency. Sequential trials repeated the same
payload; concurrency used different seeded payloads, with two clients
per pair and two pairs per size. Comparisons are descriptive rather
than controlled overhead estimates. Request prep time was excluded.

| Region | Stops | Concurrency | Individual elapsed seconds | Mean s | Maximum s |
|---|---:|---:|---|---:|---:|
| Bremen | 25 | 1 | 0.19, 0.24 | 0.215 | 0.24 |
| Bremen | 60 | 1 | 0.36, 0.37 | 0.365 | 0.37 |
| Bremen | 100 | 1 | 0.52, 0.53 | 0.525 | 0.53 |
| Upper Bavaria / Munich | 25 | 1 | 0.307, 0.289 | 0.298 | 0.307 |
| Upper Bavaria / Munich | 60 | 1 | 0.598, 0.613 | 0.6055 | 0.613 |
| Upper Bavaria / Munich | 100 | 1 | 0.909, 0.892 | 0.9005 | 0.909 |
| Upper Bavaria / Munich | 250 | 1 | 3.984, 4.029 | 4.0065 | 4.029 |
| Upper Bavaria / Munich | 25 | 2 | 0.504, 0.509, 0.420, 0.442 | 0.46875 | 0.509 |
| Upper Bavaria / Munich | 60 | 2 | 0.810, 0.816, 0.710, 0.680 | 0.754 | 0.816 |
| Upper Bavaria / Munich | 100 | 2 | 1.355, 1.365, 1.347, 1.295 | 1.3405 | 1.365 |
| Upper Bavaria / Munich | 250 | 2 | 6.373, 6.383, 6.245, 6.764 | 6.44125 | 6.764 |

30/30 reported requests feasible, all requested stops served (2,980
synthetic stop assignments counting repeats, not unique deliveries),
matrix and geometry source osrm, empty warnings. All 16 concurrent
responses additionally passed the assigned-stop ID equality check.
Sequential responses reported zero unassigned stops; their script did
not independently reconcile individual IDs. Observed maxima were
below the informal 5/10/15/30-second screening targets by size.
The small samples do not establish p95, throughput capacity, real
customer route quality or a service-level agreement.

## Post-workload memory snapshots

| Measurement | Bremen sequential | Munich sequential | Munich concurrent |
|---|---:|---:|---:|
| API memory (MiB) | 306 | 216.9 | 297.4 |
| OSRM memory (MiB) | 55.11 | 379.8 | 383.7 |
| Combined (MiB) | 361.11 | 596.7 | 681.1 |
| Host available RAM (GiB) | 5.0 | 4.6 | 4.5 |
| Host swap used | 0 B | 0 B | 0 B |

These are docker stats / free snapshots after workloads, not peak
memory or sustained measurements. Final /ready returned all four
checks true. No additional infrastructure purchases were reported;
electricity, bandwidth and operator time are not costed.

## Conclusion and next gate

Useful local/regional development host; defer hardware purchases.
Do not infer production suitability, nationwide coverage or commercial
acceptance. Preserve the formal Sprint 19C/20A hardware gate and
Sprint 19F evidence rules. This human summary is not a campaign.json
artifact and must not be used as substitute acceptance evidence.

Next: capture exact revision and image digests, test authenticated
durable isolated jobs with a disposable database and more representative
delivery constraints, collect peak resource samples and sustained load,
and rehearse backup/restore and interruption recovery. If formal
acceptance is required on this host, review a separately scoped
resource-limited protocol rather than silently bypassing the existing
memory floor. Verify deployment security, TLS, privacy/legal review,
device workflows, and customer acceptance before real customer data.

Private operator-generated munich-benchmark.json and
munich-concurrency.json remain local; no raw reports, map extracts,
database files, host identifiers beyond hardware model, or credentials
are committed. This document transcribes the operator's pasted terminal
observations; it was not independently executed or verified by the author.
