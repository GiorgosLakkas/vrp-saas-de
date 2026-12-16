# CLAUDE.md

Guidance for Claude (and any other contributor) working in this repository.

## Project

A commercial B2B Vehicle Routing Problem (VRP) SaaS optimization engine for
the German logistics market. The engine ingests customer stops, vehicle
capacities, shift constraints, and optional time windows, and returns
cost-minimized routes via a two-phase local-search + MIP-repair solver.

This file is binding. Any code generated or edited in this repo, by Claude
or otherwise, must follow the rules below. If a request conflicts with
these rules, flag the conflict instead of silently violating a rule.

## Production security

Sprint 13A production-mode configuration, admission limits, proxy trust and
security boundaries are documented in docs/SPRINT13A.md. Development mode
is trusted local use only; production-mode checks are not a deployment certification.

## Architectural Rules (strict, non-negotiable)

### 1. Clean-Room & Licensing

- **Never** import, call, reference, or add as a dependency `gurobipy`, or
  any other commercial/restrictively-licensed solver (CPLEX, Xpress, etc.).
- All Mixed-Integer Programming (MIP) subproblems — e.g. Phase 2 micro-surgery
  repair — **must** use `highspy` (HiGHS), which is open-source (MIT/Apache).
- All fast local-search loops (route evaluation, neighborhood moves,
  promise-matrix scans) **must** be JIT-compiled with `numba` via `@njit`,
  not pure-Python loops, once they sit on a hot path.
- Do not vendor, copy, or transcribe code from commercially licensed solver
  SDKs, examples, or documentation.

### 2. Asymmetric Matrices (no Euclidean distance)

- Optimization code **never** computes distance or duration from
  coordinates (no `sqrt((x1-x2)**2 + (y1-y2)**2)`, no haversine, etc.) at
  solve time.
- All cost evaluation reads from pre-computed, possibly asymmetric, 2D
  NumPy arrays:
  - `distance_matrix[i, j]` — meters, `float64` or `int32`.
  - `duration_matrix[i, j]` — seconds, `float64` or `int32`.
- Index `0` is always the depot. Indices `1..N` are customer nodes.
  `distance_matrix[i, j] != distance_matrix[j, i]` is expected and must be
  handled correctly (no symmetry assumptions, no `i < j` shortcuts).
- These matrices are produced upstream by `app/services/osrm.py` and passed
  into the solver as read-only inputs; the solver layer must not recompute
  or mutate them.

### 3. Commercial Constraints

Every route in the solution state must track, per vehicle:

- **`capacity`** — physical load carried, checked against the vehicle's
  max capacity at every point along the route. Capacity may be a single
  scalar (`vehicle_capacity`, flexible fleet) or per-vehicle
  (`route_capacities`, fixed heterogeneous fleet) — see "Fixed fleet &
  heterogeneous capacities" below. Never collapse the per-slot array back
  to a scalar; `state.true_capacities()` is the one place that resolves it.
- **`duration`** — total shift time = driving (from `duration_matrix`)
  **plus** each visited customer's `service_time` **plus** idle waiting
  (time spent parked before a customer's `earliest_arrival`) **plus**,
  when `enforce_arbzg_breaks` is set, the mandatory German ArbZG break (see
  below). Idle waiting is part of the shift even without time windows
  configured as a feasibility constraint — if `earliest_arrival` is given
  at all, the wait it causes still counts.
- Optional **time windows** per customer: `earliest_arrival` and
  `latest_arrival`. When present, arrival times must be propagated and
  violations tracked (not silently clamped) so they can be penalized or
  repaired.

Feasibility and the objective function must account for all of the above;
a "feasible" route is one that respects capacity, shift duration, and (when
given) time windows. `SolverState.evaluate()` adds
`duration_penalty_weight * total_duration_excess` to the objective
alongside the capacity and time-window penalty terms, so local search
actively repairs `max_shift_duration` violations, not just capacity ones.

#### Modeled German working-time breaks (Sprint 9B)

- `enforce_arbzg_breaks` remains opt-in (default False). The deterministic
  policy uses 30 minutes at 6 h of cumulative work if further work is needed,
  then 15 minutes at 9 h if further work is needed, and 15 minutes after each
  further 6 h of work. Exactly ending at a threshold does not require another
  pause. Additional pauses on long hypothetical shifts do not make them legal.
- `state._route_schedule_njit()` is the common work/shift/lateness kernel for
  state, local search (time-window branch), MIP repair and both API endpoints.
  The no-window JIT scan retains O(1) work deltas using `_shift_seconds()`.
  `arbzg_break_seconds()` gives statutory minimum totals only, not a timetable.
- Windows constrain **arrival**, not start or completion of service, as
  previously. Waiting not covered by a modeled break counts as work; an opening
  during a break is snapped to its end. Breaks are not counted twice.
- The API adds `break_events` (start/end/duration seconds relative to t=0)
  and `break_events_truncated`; shift time includes all breaks even when the
  event list is capped. Old saved plans require recalculation for timed breaks.
- This is a **planning approximation**, not legal certification. It assumes
  travel and service may be interrupted and does not identify safe parking,
  validate actual rest, or enforce all driving-time, maximum daily work,
  daily/weekly rest or sector-specific rules. Real-world validation is needed.
  Relevant references: https://www.gesetze-im-internet.de/arbzg/__4.html
  and https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:02006R0561-20241231.
- Do not duplicate the schedule in Python serializers or JavaScript; the
  dashboard and manifest consume the schedule returned by the API.

#### Fixed fleet & heterogeneous capacities

- `route_capacities` (sequence of per-vehicle capacities) or `max_vehicles`
  (count, flexible scalar capacity) switches a `SolverState` into **fixed
  fleet** mode: exactly one route slot per vehicle, sorted descending by
  capacity, padded with empty `[0, 0]` slots up to the fleet size.
  `state.fixed_fleet` reports which mode is active.
- `state.true_capacities()` returns the real per-slot capacity array; use it
  (and `state.true_capacity_excess()`) for feasibility everywhere — never
  assume `state.vehicle_capacity` applies to every slot once
  `route_capacities` is set (it is only the *largest* vehicle's capacity,
  kept for the few call sites that legitimately want one number).
- For uniform shifts, `state.canonicalize_routes()` relabels routes so heavier loads sit on
  larger-capacity slots (empty routes last). It is cost-neutral for
  distance/shift/time-windows and never increases capacity excess, but it
  is an optimization/placement heuristic, not a feasibility requirement —
  every scan and the Phase 2 MIP must already respect whatever capacity is
  assigned to whatever slot without relying on canonical order. Call it
  after any move that can change route membership in fixed-fleet mode.
- Sprint 9: `route_shift_limits` optionally pairs each vehicle capacity with a
  shift limit, sorted together by descending capacity (stable ties). Use
  `state.shift_limits()` / `state.shift_limit_of(slot)` for state, scans and MIP.
  Mixed shifts disable load-only canonicalization: it could create violations.
  Construction matches intact routes to compatible slots, then uses best-effort
  placement for unmatched routes. This is a heuristic, not a feasibility proof.
- Sprint 9D/9E: when total demand exceeds fleet capacity, the API uses
  `app/services/overflow.py` to construct a partial service plan in real,
  fixed heterogeneous capacity+shift vehicle slots. Scheduling uses the
  existing break/departure kernels, not coordinates. Selected stops are
  strictly checked for capacity, break-aware time windows and shift limits.
  This does not prove maximum delivered order count or global optimality.
- The overflow heuristic processes higher `priority` (0..100) first,
  then smaller demands, then earlier deadline. Priorities are also preserved
  through CSV parsing and geocoding. `priority` is not a substitute for a
  formal weighted-service MIP model.
- Unserved orders have explicit reason codes in `unassigned_orders`.
  Reasons are heuristic diagnostics, NOT proofs of intrinsic infeasibility.
  A compatibility `UNASSIGNED` route includes the IDs for older clients,
  but `dispatchable=false` prohibits navigation, driver manifest export
  and operating distance assumptions. `served_distance_km` measures actual
  assigned routing; `served_routes_feasible` separately reports whether
  those routes satisfy constraints. Overall `feasible=false` if any
  customer remains unassigned. Do not calculate ROI on the hypothetical
  `UNASSIGNED` route or mistake it for a vehicle.

### 4. Code Structure

| File | Responsibility |
|---|---|
| `app/solver/state.py` | Solution state, route arrays, load/duration trackers, objective evaluator. |
| `app/solver/local_search.py` | Promises matrix, local search operators, Phase 1 infeasible-space oscillation. |
| `app/solver/mip_repair.py` | Phase 2 micro-surgery MIP repair using `highspy`. |
| `app/solver/engine.py` | Main solver loop coordinating Phase 1 and Phase 2. |
| `app/services/osrm.py` | Async client for OSRM `/table/v1/driving/` matrix extraction. |
| `app/api/routes.py` | FastAPI `POST /api/v1/optimize` endpoint. |

Keep this separation strict:
- Matrix/IO concerns (`services/osrm.py`) never leak into solver internals.
- API/serialization concerns (`api/routes.py`) never leak into solver
  internals; the API layer maps request/response schemas to/from solver
  state, nothing more.
- `engine.py` is the only module that orchestrates Phase 1 ↔ Phase 2;
  `local_search.py` and `mip_repair.py` should not call each other directly.

## Tech Stack

- Python, FastAPI + Pydantic (API layer, async)
- NumPy (state arrays, matrices)
- Numba `@njit` (hot-path local search)
- HiGHS via `highspy` (MIP repair)
- httpx or aiohttp (async OSRM client)

## Conventions

- Node indexing: `0` = depot, `1..N` = customers, consistently across
  `distance_matrix`, `duration_matrix`, and route arrays.
- Distances in meters, durations/times in seconds, unless explicitly
  documented otherwise at a boundary (e.g. API request/response may use
  different units and must convert at the edge).
- No commercial solver dependencies anywhere in `pyproject.toml` /
  `requirements.txt`.

## Phase 1 / Phase 2 conventions

- **Feasibility is always judged against the true `vehicle_capacity`.** The
  Phase 1 infeasible phase relaxes capacity via `state.capacity_relaxation_gamma`,
  which shapes the *penalized objective only*. Use `state.is_feasible()` /
  `state.true_capacity_excess()` for feasibility, never `total_capacity_excess`.
- **Phase 2 (`mip_repair.py`) is anytime.** Default: greedy warm start +
  50 ms HiGHS limit => feasibility available from t=0, full call < 100 ms.
  Success is `MipRepairResult.capacity_feasible`, not `status == "optimal"`.
  Without the warm start HiGHS needs ~160-340 ms on 60-node models.
- Phase 2 restores *capacity* only, and cannot open new routes: if total
  demand exceeds the capacity of the existing routes it reports residual excess.
- Only `engine.py` runs Phase 2; it does so when Phase 1 exits its infeasible
  phase, then calls `Phase1Oscillator.sync_after_external_change()`.
- Phase 1 operators take an optional absolute `deadline` (`time.perf_counter()`)
  so the engine's time budget holds; keep new operators deadline-aware.
- **Phase 2 must never trade a capacity fix for a new shift or time-window
  violation.** Two layers enforce this, and both must stay in place:
  1. `precompute_cost_benefit()` filters each candidate `(customer, route)`
     insertion to only the *safe* positions — ones that don't grow the
     target route's shift excess or time-window violation beyond what it
     already had (`insertion_cost[i, r] == inf` when no safe position
     exists). This is exact, O(route length) per candidate, computed once
     up front, not inside the MIP.
  2. `_build_model()` additionally carries a **linearised duration guard**
     (extra rows + non-negative slack columns, priced like capacity excess)
     whenever a finite `max_shift_duration` exists. This catches the case a
     per-candidate filter cannot: several individually-safe insertions into
     the *same* route that are jointly unsafe (their added shift seconds
     sum past the limit even though no single one would).
  3. As a last-resort safety net, `mip_repair()` re-checks the real
     (non-linearised) shift/time-window state after applying the solver's
     moves and **rolls back** if it got worse (`MipRepairResult.rollback_reason`
     — `"shift"` or `"time_window"`), rather than ever leaving behind a
     fresh violation. `MipRepairResult.applied` reflects whether the moves
     stuck.
- Phase 2's objective also rewards purely distance-profitable reshuffles of
  *already-feasible* customers (not just the customers causing the
  overload) wherever a safe cheaper position exists — including relocating
  a customer with a tight time window itself, as long as its own arrival
  time doesn't change. This is by design, not a bug: don't write Phase 2
  tests that assume only the minimal necessary moves happen. Assert on
  final feasibility and on the untouched route's *contents* (found by
  searching `state.routes` for a known customer id), not on exact move
  lists or fixed route indices — `canonicalize_routes()` can and does
  relabel which index holds which route after a repair.

## Phase 1 scan, API and OSRM conventions

- **Neighborhood scans live in numba.** `local_search.py` packs routes into a
  padded `routes_buf`/`route_lens` once per iteration; `scan_best_move` (njit,
  `cache=True, nogil=True`) sweeps relocation, swap and 2-opt and returns ONE
  `(op_type, r1, idx1, r2, idx2, delta_cost)`; Python applies it once. Never add
  per-candidate Python work, `SolverState` copies or Python route evaluation to
  a scan (`test_full_neighborhood_scan_stays_in_numba` guards this).
- Distance and capacity deltas are O(1). Time-window deltas are exact but
  O(route length) in numba, only for candidates a lower bound cannot rule out.
- **Any change to a scan delta must keep `tests/test_local_search_numba.py`
  green**: it compares the scan against an independent brute force.
- The scan is best-improvement and deterministic. It will walk into infeasible
  space if the capacity penalty is weak, so `SolverEngine` auto-scales it
  (`auto_penalty_weight` = max_distance / max_demand) unless overridden.
- **First run compiles numba kernels (~5 s) and caches them on disk**; later
  runs load them in ~0.3 s. The API calls `warmup_solver()` in its lifespan so
  requests never pay either cost.
- **OSRM:** only `app/services/osrm.py` talks to OSRM. Coordinates are
  `(lon, lat)`; index 0 is the depot. If OSRM is down or unconfigured
  (`OSRM_BASE_URL` empty) a deterministic Haversine x 1.35 @ 35 km/h estimate
  is used and the API response carries a warning saying so.
  **Known limitation, keep stating it**: `test_osrm.py` exercises this
  client against a mocked `httpx` transport only; it has not been verified
  against a live OSRM server.
- **API layer** (`app/api/routes.py`) only maps schemas <-> solver.
  - If total order demand fits the total fleet capacity, the request uses
    **fixed heterogeneous fleet mode**: each vehicle's real `capacity` is
    passed through as `route_capacities`, and nothing is `UNASSIGNED`.
  - Otherwise (demand > total fleet capacity), the API runs the bounded
    heterogeneous partial-service planner. Unassigned orders are explicit,
    and their compatibility placeholder is marked non-dispatchable.
  - In fixed fleets and partial-service overflow, each slot has its own
    `max_shift_seconds` (unset means no limit). `enforce_arbzg_breaks`
    remains a solver-wide `solver_config` flag.
  - `time_limit_seconds` is a soft matrix/solve target by default, not an end-to-end hard timeout. See Sprint 11A for isolated execution.
  - Sprint 9C: shared planning-day `earliest_departure_seconds` and
    `latest_departure_seconds` (both default 0, bounds 0..86400). Each route
    independently searches that interval with the shared Numba scheduler.
    Customer windows and stop/break timestamps are relative to the planning
    epoch, not the selected departure. Shift duration excludes pre-departure
    idle time. Candidate selection minimizes existing weighted shift/lateness
    penalties; ties minimize elapsed shift, then prefer the earlier departure.
    The search is bounded and heuristic, not a proof of continuous optimality.
    Vehicle-specific departure windows and calendar/timezone semantics remain
    future work. No-window/fixed-departure requests retain a fast path.

## Sprint 10A — Performance measurement harness

- Offline harness in benchmarks/fixtures.py and benchmarks/run.py only;
  it does not change optimization logic or import commercial solvers.
- Uses seeded *synthetic* asymmetric distance/time matrices. NOT live OSRM,
  CVRPLIB, Solomon, or real-world German travel costs.
- Default runner warms Numba and HiGHS outside measured cases. Each run
  reports machine/dependency metadata, seed, profile, feasible route count,
  serviced/unassigned counts, distance, wall and CPU time, and constraint
  violations. The JSON/CSV outputs contain measured values only.
- A comparison to the solver's constructed starting distance is meaningful
  ONLY if the starting and ending solutions are both feasible and cover the
  same orders. Never label this a gap to optimum or competitor performance.
- Process RSS is cumulative high-water, not per-run peak memory. Synthetic
  benchmark is not evidence of compliant German break scheduling.
- CI runs a small synthetic smoke scenario and retains JSON+CSV artifacts.
  Full 25..1000 seed series is a separate controlled-machine task, not CI.
- Read benchmarks/README.md before adding reference solvers or public datasets;
  review dataset licenses, normalization and constraint comparability first.


### Sprint 10B benchmark process isolation

- benchmarks/scale.py orchestrates per-case fresh interpreters via
  benchmarks/worker.py. It does not change the production solver or API.
- The worker warms HiGHS/Numba before measuring run_case. Subprocess total
  time includes Python startup, warm-up and fixture generation.
- worker_peak_rss_mib_including_warmup is process high-water RSS, not pure
  solver allocations. All matrix inputs remain synthetic and asymmetric.
- Every case has a hard wall-clock timeout and a visible outcome: ok,
  timeout or error. Never omit failures from campaign denominators.
- Worker BLAS/Numba thread counts are set to 1 for more interpretable
  cross-case CPU measurements. GitHub-hosted runners are NOT pinned hardware.
- The pull-request workflow smoke uses one seed each at 25/50/100/250/500/1000
  customers; the manually triggered workflow covers 25..1000 with multiple
  seeds. No production SLA claim should be made from smoke data.
- See benchmarks/README.md. Preserve all existing clean-room/solver guards.


### Sprint 10C — external solver reference policy

- benchmarks/baselines.py and benchmarks/compare.py are OPTIONAL benchmark
  tools using OR-Tools (Apache-2.0) and PyVRP (MIT). Their pinned packages
  are only in requirements-benchmark-optional.txt and the optional CI job.
  NEVER import either library into app/solver/ or production API code.
- The first valid comparison is CVRP ONLY: directed rounded integer-metre
  distance matrices, exactly the same mandatory customers and integer
  capacities, fixed fleet, same depot and distance-only objective.
- The comparison excludes ArbZG breaks, shifts, waiting/time windows, overflow
  and depot departure; unsupported constraints must NOT be silently dropped
  from a supposedly apples-to-apples benchmark.
- Every engine output is independently verified for exact customer coverage,
  actual per-slot capacities and directed distance. Status no_solution
  is NOT a proof of mathematical infeasibility. Crashes/timeouts are retained.
- "difference_to_best_observed_pct" is the difference to the best solution
  found among VALID runs on the SAME case, not an optimality/known-best gap.
- The dependency-heavy CI is separate from the basic production test job.
  Refer to benchmarks/README.md before altering benchmarking methods.


### Sprint 10D — soft-deadline observation and profiling

- `EngineStats` now measures construction, initial repair, oscillator
  setup, Phase 1 inclusive time, Phase 1 scan/step time, longest step,
  finalization, and post-solve budget overrun. The stats describe actual
  elapsed time, not a guarantee of latency control. Counters record scans
  crossing the loop deadline and construction exhausting the loop budget.
- Production algorithm, highspy and numba kernels are unchanged. Never
  interpret the nominal `time_budget_seconds` as a hard timeout:
  `local_search_step()` checks before invoking a compiled scan, not during
  it; route construction and some HiGHS setup/finalization can also exceed
  a soft deadline. Real hard timeouts require worker isolation.
- Sprint 22D (docs/SPRINT22D.md): issue #12's overrun was a first-call
  Numba compile of a read-only-matrix signature inside the timed solve.
  Any new kernel argument type needs a warm-up outside timed work;
  `tests/test_solver_deadline.py` checks this by signature, not by time.
- `benchmarks/baselines.py` includes measured phase metrics on RoutePilot
  comparison rows. `benchmarks/phase_diagnostics.py` summarizes **actual**
  comparative CVRP JSON reports; do not fabricate timing data.
- Profile outputs overlap: Phase 1 steps are a subset of Phase 1 inclusive
  time, and repair time can occur in initial setup, Phase 1 or finalization.
  Do not sum overlapping timings or call high-water RSS per-phase memory.
- Benchmark-only OR-Tools/PyVRP remain outside app/solver. Reference
  comparisons still exclude break/window/shift/overflow constraints.


### Sprint 10E — API concurrency and HiGHS repair diagnostics

- benchmarks/api_load.py exercises the real FastAPI app using httpx
  ASGITransport with deterministic, synthetic offline requests. Benchmarks
  must use a temporary DATABASE_PATH and no live OSRM or personal data.
- The concurrency results include attempted/valid/failed responses,
  p50/p95/p99 latency and throughput, but are IN-PROCESS only: no uvicorn,
  networking, reverse proxy, distributed workers or customer tenancy.
- benchmarks/README.md documents manual workflow inputs, reproducibility,
  and why there is no production SLA or hard timeout guarantee.
- app/solver/mip_repair.py now records six timing stages inside each
  HiGHS repair round; app/solver/engine.py aggregates them into EngineStats.
  Benchmark comparison and phase diagnostics export real values.
- No optimization objective or move constraints were changed, and highspy
  and numba remain the only production solver dependencies.
- The MIP stage instrumentation is observational: it does not fix the
  phase-2 deadline overrun in issue #12; do not advertise full deadline
  enforcement or production-load readiness.


### Sprint 11A — opt-in isolated optimization workers

- Set ROUTEPILOT_WORKER_MODE=isolated to run both fixed-fleet and overflow
  optimization in a fresh local Python subprocess. Default remains thread
  mode for compatibility. No new packages or cloud services are required.
- The parent fetches matrices, handles HTTP and persists successful responses.
  The child receives only solver inputs and returns the existing result.
  No changes to solver objectives, route constraints or distance calculations.
- Each worker has a separate 30-second readiness/warm-up cap, then a hard
  active-execution cap equal to the request's remaining time budget (after
  matrix fetching and a 50 ms reserve). Its internal soft search target is
  80% of this remaining budget. A timeout kills and reaps the child and
  returns HTTP 504; worker failure or occupied slots returns HTTP 503.
- There are at most two isolated workers per API process; no distributed
  queue, tenant quotas, job progress or cancellation endpoint yet. Awaiting
  task cancellation cleans up the child; HTTP disconnect alone is not
  guaranteed to cancel the task.
- Startup, parent-side geometry/serialization and database I/O remain outside
  the active worker cap. solve_time_ms includes worker startup; no hard
  end-to-end HTTP SLA is implied. Issue #12's internal solver overrun remains
  observable; isolation bounds its impact, not the internal algorithm.
- Private temporary files carry server-generated pickle objects only; never
  accept a user-supplied pickle or expose the files. This is process isolation,
  not a security sandbox; abrupt parent death and OS/container resource
  limits still need operational validation.
- Run tests/test_solver_worker.py plus the entire existing regression suite
  before merging. Keep the default thread mode until isolated-mode warm/cold
  and concurrent performance are measured on target infrastructure.


### Sprint 11B — asynchronous optimization jobs (single-process beta)

- With ROUTEPILOT_WORKER_MODE=isolated and normal FastAPI lifespan enabled,
  POST /api/v1/optimization-jobs accepts the existing OptimizationRequest
  and returns HTTP 202 with an opaque job ID and snapshot.
- GET /api/v1/optimization-jobs/{job_id} polls status and returns the
  existing OptimizationResponse as result on success. DELETE at the same
  URL requests cancellation; finalizing (history write in progress) returns
  HTTP 409. Terminal cancellation requests are idempotent.
- States: queued, running, cancelling, finalizing, succeeded, failed,
  cancelled. No invented progress percentage; timestamps are UTC.
- One running job and eight queued jobs per API process, FIFO; saturation
  returns 503 with Retry-After. Most recent 32 terminal job snapshots are
  retained in memory. Expired IDs return 404. Queue wait is not solver time.
- Jobs reuse the existing matrix, solver, route description and persistence
  path. They force the isolated worker mode. Cancelled/failed executions
  cannot enter the history-write phase; finalizing jobs drain at shutdown.
  Successful results are saved in the existing SQLite run history.
- Job IDs, pending work and polling results do not survive process restart.
  The manager is not shared between Uvicorn processes and is not tenant
  scoped. Only trusted local single-process installations are supported.
  Synchronous optimize calls still share the two underlying worker slots;
  contention can return 503. No distributed queue or guaranteed SLA.
- Dashboard and synchronous endpoint remain unchanged. Do not expose job
  endpoints publicly before authentication/authorization and tenant isolation.
  No new dependencies or paid infrastructure.


### Sprint 11C — database foundation (SQLite and PostgreSQL)

- app/db.py is the stable repository API for fleet profiles and optimization
  history. app/services/storage.py owns DB connections, SQL parameter adaptation
  and schema initialization. No database logic belongs in solver modules.
- SQLite remains the default (DATABASE_PATH), with existing IDs and JSON
  snapshots preserved by transactional adoption of the legacy schema into
  version 1. Unknown versions and incompatible legacy tables fail rather
  than being silently stamped. Back up existing files before upgrading.
- Set ROUTEPILOT_DATABASE_URL to an explicit postgresql:// or postgres://
  connection URL to select PostgreSQL. Use an environment variable or secret
  manager, never commit real credentials. No silent SQLite fallback on failure.
  PostgreSQL support uses psycopg 3. The schema is initialized on first access.
- Both backends retain the existing 25-run global history and profile API.
  Transactions roll back on failure. PostgreSQL run-history writes are
  serialized by a transaction-level advisory lock; schema initialization
  is also serialized. Connections are short-lived, not pooled.
- Switching backend does NOT copy existing SQLite data. A production data
  transfer, backup/restore rehearsal and future schema upgrades are separate
  work. This migration establishes version 1, not a complete migration framework.
- The PostgreSQL CI workflow starts a disposable PostgreSQL 16 service and
  runs backend contract tests, including concurrent writes and rollback.
  Local tests skip PostgreSQL unless ROUTEPILOT_TEST_POSTGRES_URL is supplied.
  Test schemas are unique and removed after each test.
- Still single-installation, no authentication or tenant scoping, no durable
  job queue, no public deployment. Tenant-aware schema and authorization
  are Sprint 11D work.


### Sprint 11D — private beta API authentication and tenant ownership

- Schema v2 adds organizations, accounts, expiring/revocable access keys and
  nullable organization foreign keys on profiles and runs. Existing rows
  remain unowned and accessible ONLY in trusted local mode. Do not silently
  assign historical data to an organization. Back up before migration.
- ROUTEPILOT_AUTH_MODE=required protects the /api/v1 router with Bearer
  authentication; local (default) retains the trusted offline dashboard
  and can never read owned profiles, runs or jobs. Invalid mode fails closed.
- Keys are operator-issued via python -m app.services.auth, cryptographically
  random, stored only as SHA-256 digests, expire after 1–90 days and can be
  revoked. Roles admin/dispatcher may read and mutate company data; viewer
  may only read. Admin currently has no additional HTTP management privileges.
- Tenant scope is derived solely from the authenticated account, not caller
  body/query parameters. All profile and history lookups, deletes, history
  retention, synchronous and asynchronous persistence, and job lookup/cancel
  enforce this scope. Foreign objects return 404; history retains 25 per scope.
  No cross-tenant geocoding cache in required mode. Job queue and retention
  remain globally bounded per process, not per tenant.
- API credentials are not a browser login system; the current dashboard is
  local-mode only. Do not put bearer keys into browser storage or expose them
  to the existing external CDN scripts. Browser session authentication,
  password recovery, invitations, account management, rate limiting and
  deployment behind HTTPS remain future work. No public deployment claim.
- Revocation blocks subsequent requests; already-admitted jobs may finish.
  Organization membership management and historical data adoption are operator
  tasks; never auto-adopt legacy data. Health/docs and static dashboard remain
  public; protect infrastructure access at deployment.
- Tests cover API authentication/roles, cross-company profile/history/job
  isolation, expiry, revocation and per-company history retention. Real
  PostgreSQL CI runs the storage isolation contracts. Solver unchanged.


### Sprint 11E — container deployment and end-to-end integration

- Fix OSRM download staging to rename the actual region-specific .part file;
  preprocess and serve the same routepilot.osrm graph. Download-only does not
  remove the existing graph. OSRM_IMAGE permits pinning a tested image;
  existing default is latest, not a reproducible digest (default pinned to
  a verified digest in Sprint 22B, docs/SPRINT22B.md).
- The container integration CI workflow builds the actual API image and runs
  Docker Compose with an isolated worker, required authentication, PostgreSQL
  16 and a real OSRM engine. The tiny generated OSM graph is fictional: it
  checks routing plumbing, not German road coverage or accuracy.
- The external HTTP smoke verifies readiness, matrix and geometry provenance
  without fallback, assigned-order integrity, two concurrent sync calls,
  exhausted-budget 504 and subsequent success, async jobs, 401/403, cross-
  tenant 404, key revocation, no-store headers, and durable history across
  an API container restart. Job IDs intentionally expire at restart.
- Separately exercise the worker supervisor's actual child-process startup,
  timeout, crash and cancellation tests in the API container. The HTTP
  exhausted-budget case is a pre-execution rejection, not evidence of a
  running optimizer being killed. No fault injection endpoint is exposed.
- CI publishes synthetic wall-clock observations only; this is a smoke, not a
  throughput benchmark or SLA. Real Bavaria OSRM still needs the optional
  live graph test, and scale/concurrency, failure recovery under load,
  durable jobs, TLS/reverse proxy, backup/restore, per-tenant quotas, browser
  sessions, production secret handling and external security review remain
  outstanding. Never test load against a public OSRM demo server.
- Use disposable stack only: integration Compose includes test-only database
  credentials and teardown deletes its volumes. Do not reuse a customer
  project or database. No solver changes or additional paid services.


### Sprint 12A — authenticated browser workspace and asynchronous UX

- Private beta sign-in exchanges an existing operator-issued high-entropy
  access key for a separate opaque session token. Schema v3 stores session
  digests only, expiry at most eight hours and never beyond the key expiry.
  Revoking the key invalidates all linked sessions; logout deletes that
  session. No keys in browser storage; only language preference persists.
- Required mode redirects anonymous dashboard visitors to /login. Cookie
  authentication uses HttpOnly, SameSite=Strict, Secure on configured HTTPS.
  State-changing cookie requests and login/logout require an exact configured
  Origin. ROUTEPILOT_PUBLIC_ORIGIN defaults to http://localhost:8000;
  HTTP is permitted only for loopback development. No password or public
  registration system. Bearer API clients and trusted local mode stay intact.
- Docker builds local pinned MapLibre/Tailwind assets; required mode rejects
  missing assets rather than loading external JS and applies a self-only
  script CSP (existing inline dashboard JS still allowed). Local source
  development requires bash scripts/build_frontend.sh with Node/npm.
  Dependency transitive versions are not locked (locked in Sprint 22B,
  docs/SPRINT22B.md); complete CSP/XSS audit and
  production TLS/proxy configuration remain outstanding.
- Workspace header displays company/role and sign-out. Isolated mode submits
  async jobs, polls truthful status, enables cancellation only when allowed,
  and rejects stale result rendering if the scenario changed. No percentage
  estimate. Reload/cross-tab awareness of outstanding jobs was added in
  Sprint 22C (docs/SPRINT22C.md); results are never adopted across tabs.
- Browser smoke uses actual Chromium against disposable Compose; verifies
  login, local map library, cookie properties, CSV upload, async solve,
  translation and logout. Tile network blocked in automated browser smoke.
  CI must pass before merge. No paid infrastructure.


### Sprint 12B — company administration

- Schema v4 preserves existing accounts as active and adds company audit
  events. Both bearer and browser session authentication reject disabled
  accounts. Role changes take effect on subsequent requests.
- Company administrators (authenticated, active, tenant-scoped) manage only
  dispatchers/viewers in their own company. The operator provisions and
  recovers administrator accounts; company APIs never modify admins, create
  organizations, elevate users to admin, or operate in unowned local mode.
- Create member + initial access key is atomic. Issue additional expiring keys
  (1–90 days), revoke individual keys, change dispatcher/viewer role, disable
  member and revoke all keys. No reactivation or destructive account deletion.
  Company API limits: 100 accounts (including disabled), five active keys per
  member; trusted operator CLI is outside those limits.
- Mutations and audit records share a transaction. SQLite BEGIN IMMEDIATE
  and a PostgreSQL advisory lock serialize admin mutations across processes.
  The audit endpoint returns the latest 100 events; no key material is
  included. This is an application audit trail, not tamper-proof compliance
  logging; operator CLI operations are not covered.
- Bilingual team dialog is available only to authenticated admins. New key
  displayed once, never stored in localStorage; clear on dialog close or
  subsequent action. Exact-origin checks for cookie writes and no-store
  API responses retained. No email invitations or password recovery.
- Existing admitted jobs may finish after credential revocation, role
  change or disable; subsequent requests reflect current account state.
  CI includes role, tenant, CSRF, revocation, cross-backend and Chromium
  team-management tests. Public deployment remains gated.


### Sprint 12C — persistent planning drafts and order editing

- Schema v5 adds planning_scenarios; each record owns a complete draft
  snapshot (depot, vehicles, orders, solver config) and a monotonically
  increasing revision. Existing fleet profiles and run history are unchanged.
- /api/v1/scenarios supports list, detail, create, POST update and DELETE
  with expected revision; owner is derived from the authenticated account
  (NULL only in trusted local mode). Cross-company lookups return 404,
  viewer writes 403 and stale revisions 409. SQLite immediate transactions
  and PostgreSQL advisory locks serialize mutations and quota checks.
  Maximum 100 saved drafts per scope; no automatic deletion.
- Draft validation reuses Depot, Vehicle, Order and SolverConfigIn schemas;
  allows zero vehicles/orders and excess demand so users can save incomplete
  work. OptimizationRequest remains strict; drafts do not certify feasibility.
  No optimization result is stored in a draft; results remain in run history.
- Dashboard saved plans dialog supports save as new, explicit update,
  reopening, searching and deletion; replacing current scenario asks for
  confirmation. Editing individual orders supports IDs, coordinates, demand,
  service time, time windows and priority. Time windows remain relative to
  planning start. Changes require reoptimization and clear route results.
  Fleet profiles remain reusable; each draft captures its own fleet snapshot.
- History search filters the existing recent 25 runs; no expanded retention.
  No autosave, independent address-book/order database, dispatch tracking,
  historical draft versions or real-time collaborative editing.
- Added API, cross-backend concurrent revision and actual Chromium
  persistence/editing tests. No solver or paid infrastructure changes.


### Sprint 12D — business insights and onboarding

- GET /api/v1/insights returns only tenant-scoped aggregates from the latest
  retained 25 successful calculation snapshots (not all submitted jobs).
  It includes complete/feasible, other and unknown outcomes, median
  reported solve time, saved fleet and draft counts. No customer IDs,
  addresses or plan names are returned.
- Distance comparison uses only complete modeled-feasible plans with known
  matrix provenance, positive initial distance and served distance consistent
  with optimized distance. OSRM and offline estimates are grouped separately.
  OSRM provenance is not a guarantee of coverage or unpatched real distances.
  Retain signed changes and calculate weighted percentage from distance totals.
  The reference is solver initial construction, not prior actual driven routes.
  Repeated calculations can represent the same deliveries; totals are not
  realized savings or unique deliveries.
- Current-plan monthly cost projection requires explicit variable EUR/km
  (0–100) and repeated plans per month (1–31). Assumptions are ephemeral.
  No automatic labor, speed, fixed cost, subscription or tax assumptions.
  Suppress estimates for partial/infeasible/unknown results, manually
  evaluated routes and changed current planning inputs. A negative modeled
  difference remains negative. Feasibility is not legal certification.
- Bilingual business insights dialog includes cost assumptions and a
  state-based onboarding checklist (orders, fleet, saved profile, saved
  plan, completed feasible calculation). No accounting integration,
  actual mileage/dispatch tracking, expanded history, or durable cost settings.
- API and cross-database tests cover exclusions, weighted comparisons,
  isolation and retention; Chromium tests cover the dialog and cost inputs.
  No new schema, solver dependency or paid infrastructure.


### Sprint 13B — durable optimization jobs

- Schema v6 stores queued payloads, job status and terminal results. Durable
  mode is mandatory in production and optional locally via
  ROUTEPILOT_JOB_STORE=durable (requires isolated workers). Legacy memory
  mode remains the development default. Use one API supervisor per database.
- PostgreSQL holds a dedicated session advisory lock; local SQLite uses a
  POSIX file lock next to the DB (local Mac/Linux filesystem only). A database
  fencing epoch protects state mutations from stale supervisors. No horizontal
  replica scheduling, PgBouncer transaction pooling for the lease, or automatic
  failover; do not run a memory-mode API beside the durable supervisor.
- Queued jobs survive restart and resume FIFO with the current routing
  configuration. Interrupted running jobs are marked failed, cancelling jobs
  become cancelled. No automatic retry of interrupted work. Graceful shutdown
  drains an active calculation and preserves queued jobs. Already-admitted
  work remains admitted after credentials change.
- Result and history insert/prune commit atomically; repeated completion
  does not create duplicate history. Cancellation before commit wins;
  cancellation after commit returns succeeded. Completed payloads are
  cleared; results remain in job records (32 terminal jobs per scope).
  Global queue holds up to 8 waiting jobs and one active asynchronous job;
  production retains 3 outstanding jobs per company. No idempotency key
  for repeated submissions (added in Sprint 22A, docs/SPRINT22A.md). Sync
  optimization still uses its own path.
- GET /api/v1/optimization-jobs lists tenant-owned statuses without result
  bodies; GET by ID returns the result. Dashboard Jobs/Berechnungen shows
  status and allows refresh/cancel after reload. History remains the route
  restoration workflow (25 runs), not a durable dispatch ledger.
- DB operations off event loop. Storage failures stop admission/dispatch
  until restart; health exposes job_supervisor_ready. No guaranteed
  child cleanup after SIGKILL or partition; old worker results are fenced
  once a new supervisor takes ownership. No distributed scheduling/HA claim.
- Tests cover both databases, fencing, transaction rollback, cancellation,
  resume of queued jobs, actual solver and container restart. CI remains
  the merge gate.
