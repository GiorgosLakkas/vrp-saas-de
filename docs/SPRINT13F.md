# Sprint 13F — Performance engineering after the 60-stop demo

## Observed symptom and diagnostic conclusion

A local user saw more than 80 seconds for the 60-stop demo, then very fast
execution in thread/memory/offline mode and almost immediate execution in
isolated/memory/offline mode. Exact elapsed times and the isolated/durable
retest were not supplied. The cold-start cost, OSRM configuration and
database contention have not yet been isolated. Do not claim a measured
speedup or rewrite the solver based on these observations.

## Changes

- Current-schema database connections now read and validate migration
  versions without taking the migration writer lock. New/old databases
  still use the serialized migration transaction, with version rechecking
  under lock. Unknown versions fail closed. No schema-version cache,
  new tables, migration or database pooling. This reduces avoidable
  lock acquisition on auth, polling and history reads on both backends.
- Successful optimization results have an additive optional performance
  object, persisted with the original snapshot. The legacy solve_time_ms
  still measures the solver wall interval (including isolated startup).
  Manual evaluations and old snapshots may have no performance object.
- Measured matrix, solver wall, isolated startup, active execution,
  route-details, geometry and pre-persistence pipeline intervals.
  Worker startup includes launch, imports and warmup; active interval
  includes solving, child serialization and exit. Worker intervals are
  subsets of solver wall, not additive to it. No addresses, payload,
  credentials or internal paths in the timing object.
- Dashboard shows current click-to-result elapsed time and timestamp-based
  queue delay when available. Browser time includes polling/transport and
  persistence, but not subsequent rendering. Server pipeline excludes
  queue, persistence and response transport. Browser-only times are not
  persisted or shown on historical results. No assumed stage durations.

## Reproduce the comparison on a Mac

From the repository root with the Python environment activated:

```bash
python -m benchmarks.demo_latency --orders 60 --repeats 2 --budget 3.5
```

The report is reports/sprint13f/demo-latency.json. Each mode has its own
temporary SQLite database and fresh server process; existing customer
data is never used. The HTTP client is in-process, but isolated modes
launch actual solver children. Start-up is measured separately from
each first and repeat run. Existing Numba caches are used by default;
use --fresh-cache to measure an independent fresh cache per mode.
Cold compilation can be expensive and the child benchmark has a bounded
timeout; a failure/timeout is recorded rather than discarded.

For scale measurements:

```bash
python -m benchmarks.demo_latency --orders 25 60 100 250 --repeats 2 --budget 10 --output reports/sprint13f/scale.json
```

60 uses the exact built-in demo (time windows, heterogeneous capacities,
modeled breaks); the other sizes use synthetic capacity-only scenarios.
Compare like-for-like scenarios only. CI smoke uses 10 seconds of
solver budget and requires all six demo results feasible with 60 served.
This is a contract/measurement gate, not a latency threshold. The default
3.5-second demo budget is unchanged. No actual OSRM or browser rendering
in this benchmark; use Sprint 13D for road/network measurements.

## Next decision

Review actual first vs repeat results and the user's on-Mac dashboard
timing breakdown. If worker startup dominates repeat runs, implement and
measure a bounded pre-warmed worker lifecycle while preserving process
kill/reap, isolation, tenant boundaries and cancellation. If routing
dominates, evaluate tenant-scoped bounded matrix caching and OSRM
deadlines. Do not introduce shared customer coordinate caching or
persistent cross-tenant solver processes before evidence justifies it.
If queue/storage dominates, profile PostgreSQL/SQLite I/O and journal
transactions. Do not relax feasibility or commercial constraints.

Proposed 60-stop repeat UX target: 3–6 seconds end-to-end on agreed
hardware and representative data, subject to measurement. No SLA claim.
Real Bavaria, deployment capacity and longer soak remain beta gates.
