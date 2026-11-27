# Sprint 15A — Real-road evidence

The manual RoutePilot real Bavaria validation workflow now runs the built-in
60-stop demo three times with identical inputs (only the solver budget is
overridden to 30 seconds), before the standalone matrix checks and varying
25/60/100/250-stop HTTP load. The demo step requires fully feasible,
unpatched OSRM matrix and geometry, no blocking warnings (only the exact
modeled-break review advisory is accepted; see SPRINT15E), timing and successful
recovery. Failed demo runs are retained and subsequent diagnostics can run
if the stack started. The overall workflow remains failed if a step fails.

## How to run

After all PR checks pass and the PR is merged, verify the exact main push
checks. In GitHub Actions run **RoutePilot real Bavaria validation** on main.
Check the account's included Actions allowance first: regional graph build
and load can consume up to the 60-minute job cap or fail for RAM/disk.
No automatic dispatch or paid infrastructure is introduced.

For a disposable local stack follow SPRINT13D provisioning, then before the
matrix checks run:

```bash
python tests/integration/sustained_load.py --graph bavaria --demo-repeat --orders 60 --concurrency 1 --requests 3 --budget 30 --strict --output reports/sprint15a/bavaria-demo.json
```

Use only the marked disposable stack; the harness creates synthetic tenants
and revokes test keys. Do not reuse customer databases or public routing
servers.

## Evidence interpretation

- First request after service readiness is not a guaranteed cold OS/kernel
  cache or Numba compilation measurement; each repeat uses identical inputs
  but isolated worker processes may still start anew.
- HTTP latency includes polling, queueing, persistence, networking; the
  measured server pipeline does not. Worker active and startup are subsets
  of solver wall, not additional phases. Queue/job durations come from
  persisted UTC timestamps. Standalone matrix and sample geometry are separate
  measurements and must not be added to the HTTP times.
- The engine's initial heuristic distance is a comparison only for a fully
  feasible result; not a customer's manual baseline or a verified ROI.
  Check road-only provenance before using it; no savings promise.
- Existing independent capacity/order-partition checks are not a full
  independent audit of time windows and breaks. Real routes may be partial
  or infeasible, and the exact demo's strict gate can fail on actual roads.
- Report includes revision, graph provenance (separate PBF hash and image
  digest), runner resources and per-attempt results, not addresses, tokens
  or full response bodies. Timings are observations, not SLA.
- No solver/production schema changes. Current real-road latency and capacity
  remain unmeasured until this workflow is run and artifacts reviewed.

## Next action

Inspect bavaria-demo.json and bavaria-matrices.json first; compare matrix,
worker startup, active execution, geometry and queue with end-to-end time.
Record the actual hardware and workload before setting latency objectives.
Only optimize a measured bottleneck. A failed graph build is an
infrastructure limitation, not a solver performance result. Full customer
validation, sustained soak, and stale-dispatch protection remain separate.
