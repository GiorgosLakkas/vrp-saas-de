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
  max capacity at every point along the route.
- **`duration`** — total shift time, defined as cumulative driving time
  (from `duration_matrix`) **plus** each visited customer's `service_time`.
- Optional **time windows** per customer: `earliest_arrival` and
  `latest_arrival`. When present, arrival times must be propagated and
  violations tracked (not silently clamped) so they can be penalized or
  repaired.

Feasibility and the objective function must account for all of the above;
a "feasible" route is one that respects capacity, shift duration, and (when
given) time windows.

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

- Python, FastAPI (API layer, async)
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
- **API layer** (`app/api/routes.py`) only maps schemas <-> solver. Mixed fleets
  are planned for the smallest vehicle capacity; more routes than vehicles means
  `feasible=false` with `UNASSIGNED` routes; `max_shift_seconds` is checked and
  reported but not optimized. `time_limit_seconds` bounds the whole request.
