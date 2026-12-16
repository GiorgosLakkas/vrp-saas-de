# Sprint 22D — Solver deadline overrun investigation (issue #12)

Status: root cause reproduced and identified. No production solver change.
Base revision: `main` at `0b589a8` (after Sprint 22A and 22B merges).

## 1. The original observation

Issue #12 (Sprint 10C comparison, CI run 45063214321, 2026-11-22): with a
nominal 0.5 s budget, capacity-only CVRP, seed 0, RoutePilot solved
8 orders in 0.400 s, **12 orders in 1.313 s**, 25 orders in 0.400 s.
The issue already stated this is not evidence of an optimality gap.

## 2. Root cause

**The overrun is Numba compiling a new type specialization of
`mip_repair._cost_benefit_kernel` inside the timed solve.** It is not
HiGHS, not local search and not a missing deadline check.

Mechanism, step by step:

1. `benchmarks/fixtures.make_case()` marks both matrices read-only
   (`matrix.setflags(write=False)`).
2. `benchmarks/baselines.solve_routepilot()` rounds the distance matrix
   with `astype` (a new, writable array) but passes the fixture's
   **read-only duration matrix** straight through.
   `SolverState` uses `np.ascontiguousarray`, which keeps a contiguous
   float64 array as-is, so the read-only flag survives.
3. Numba treats `Array(float64, 2, 'C', readonly=True)` as a different type
   from the writable array. A kernel called with it for the first time is
   compiled for that signature (or loaded from the on-disk cache, if one
   exists).
4. `warmup_solver()` and, at the time of the issue, the benchmark warm-up,
   did not call the Phase 2 cost kernel with a read-only duration matrix.
   The warm-up solve (12 orders, seed 1731) happened to need no repair.
5. In the timed run, the first Phase 1 exit from infeasible space calls
   `restore_capacity_feasibility()` → `precompute_cost_benefit()` →
   compile. That single call is not preemptible, so the solve ends late.

Which case overruns depends only on **which timed solve is the first to
need a repair** in a process whose cache does not hold that signature yet.
On a fresh CI runner the cache is empty, the 8-order seed-0 case needs no
repair, the 12-order case does, and by the 25-order case the signature is
cached on disk. That is exactly the 8 ok / 12 over / 25 ok pattern.

Sprint 10E commit `6ddad29` (same day as the CI run) already added a toy
warm-up for this signature to `benchmarks/compare.py`, but the cause was
never reproduced or documented, and nothing guarded it. This sprint does both.

## 3. Evidence

Environment: cloud container, 4 vCPU Intel Xeon @ 2.30 GHz, Python 3.11.18,
numba 0.68.1, numpy 2.4.6, highspy 1.16.1, `NUMBA_NUM_THREADS=1`.
These are not the Huawei or the GitHub runner; absolute times differ there.
Each row is a fresh Python process, as in `benchmarks/compare.py`.
"Cold" means an empty `NUMBA_CACHE_DIR` shared by the 8 → 12 → 25 sequence.
New signatures were found by diffing every solver dispatcher's
`signatures` before and after the timed solve.

### 3.1 Cold cache, warm-up as at the time of the issue (`d47216b`)

| Seed | Orders | Solve (s) | Repair calls | Repair (s) | of which `precompute_cost_benefit` (s) | HiGHS `h.run()` (s) | New signature in solve |
|---:|---:|---:|---:|---:|---:|---:|---|
| 0 | 8 | 0.400 | 0 | 0 | 0 | 0 | none |
| 0 | **12** | **1.552** | 1 | 1.545 | **1.544** | 0.0005 | `_cost_benefit_kernel` |
| 0 | 25 | 0.400 | 41 | 0.249 | | | loaded from cache |
| 1 | **8** | **1.007** | 1 | 1.003 | **1.002** | 0.0004 | `_cost_benefit_kernel` |
| 1 | 12 | 0.400 | 0 | 0 | | | none |
| 2 | **8** | **1.103** | 1 | 1.098 | **1.097** | 0.0005 | `_cost_benefit_kernel` |

Two further cold seed-0 sequences gave 1.512 s and 1.387 s for 12 orders.
In every overrun, one repair call consumed 99.9 % of the time, all of it in
the Numba precompute stage; HiGHS itself took under 1 ms. With other seeds
the 8-order case is the first to repair, so the overrun moves to it.

### 3.2 Cold cache, current warm-up (Sprint 10E): 0 of 9 overruns

Seeds 0–2 × 8/12/25 orders: every solve 0.400 s, no new signatures,
repair calls up to 176 per solve.

### 3.3 Warm cache, current warm-up: 0 of 25 overruns

| Orders | Runs (seeds 0–4) | Max solve (s) | Repair calls per run | Longest Phase 1 step (s) | Max construction (s) |
|---:|---:|---:|---|---:|---:|
| 8 | 5 | 0.400 | 0, 102, 173, 0, 0 | 0.0022 | 0.0004 |
| 12 | 5 | 0.400 | 110, 0, 0, 118, 63 | 0.0021 | 0.0004 |
| 25 | 5 | 0.400 | 42, 51, 0, 52, 47 | 0.0014 | 0.0005 |
| 100 | 5 | 0.404 | 2, 5, 5, 3, 2 | 0.0021 | 0.0039 |
| 250 | 5 | 0.401 | 0 | 0.0040 | 0.0328 |

The solve stops at 0.400 s because the engine reserves
`min(mip_time_limit + 0.01, 0.2 × budget)` for finalization.

### 3.4 Warm cache, cache load only

When the signature is missing in memory but present in the disk cache,
loading it inside the solve costs a few milliseconds (no overrun).
Disk-cache loads emit no `numba:compile` event, which is why the tests diff
signatures instead of counting compile events.

## 4. Does production have the same problem?

**Not in the measured paths.** Production matrices are writable:
`app/services/osrm.py` builds them with `np.array`/`np.ascontiguousarray`,
and arrays unpickled in the isolated worker are writable (checked with
pickle protocol 5).

The real FastAPI app was run in-process (thread mode, offline matrices)
after its normal lifespan warm-up, with five requests: the 60-stop demo,
a tight-capacity 25-stop fleet that needs repairs, the same with time
windows, with time windows + ArbZG breaks + shift limits, and an overflow
(partial service) request. **Zero new Numba signatures** were compiled or
loaded during any request, in two separate runs.

## 5. Deadline checkpoints (verified by reading the code)

| Stage | Deadline-aware? |
|---|---|
| Engine loop (`engine.solve`) | Checks `loop_deadline` before every step |
| `local_search_step` | Checks the deadline before each compiled scan, not during it; measured longest step ≤ 4 ms up to 250 orders |
| Phase 2 rounds (`restore_capacity_feasibility`) | Each round's HiGHS `time_limit` is capped to the remaining time; no new round starts after the deadline |
| Initial construction | Not preemptible; recorded in `construction_exceeded_loop_deadline` |
| Cost precompute, model build, HiGHS setup, post-processing, **first-time JIT** | Not preemptible |
| Finalization | Only repairs again if no feasible solution was ever found |

`EngineStats.budget_overrun_seconds` already reports any overrun honestly.
**The budget remains a soft target.** Hard limits exist only through the
isolated worker's process timeout (Sprint 11A).

## 6. What changed

| File | Change |
|---|---|
| `benchmarks/compare.py` | The existing Sprint 10E warm-up code moved unchanged into `warm_routepilot_benchmark()` so a test can call it, with a docstring giving the cause |
| `tests/test_solver_deadline.py` | New signature-diff regression tests |
| `docs/SPRINT22D.md` | This report |
| `benchmarks/README.md`, `CLAUDE.md` | Short pointers to this report |

**No solver code, objective, Numba kernel, HiGHS setting or API behaviour
changed.**

### Tests (no timing thresholds)

Each scenario runs in a fresh interpreter, warms up, records every solver
dispatcher's signatures, then runs a deterministic, iteration-bounded workload:
a deliberately overloaded fixed-fleet state repaired by HiGHS, plus a
40-iteration engine solve.

1. `production`: `warmup_solver()`, then writable matrices with no
   windows, with windows and shift limits, and with ArbZG breaks.
   Asserts no new signatures.
2. `benchmark`: `warm_routepilot_benchmark()`, then the exact input types
   of `solve_routepilot` (read-only fixture duration matrix).
   Asserts no new signatures.
3. Negative control: `warmup_solver()` only, then the read-only inputs.
   Asserts `_cost_benefit_kernel` **does** gain a read-only signature,
   proving the probe can see the issue #12 mechanism.

Mutation check: removing the toy pre-compile from
`warm_routepilot_benchmark()` makes test 2 fail with the exact read-only
signature. Runtime: about 3 s with a warm cache, about 17 s cold.

## 7. Options considered and rejected

* **Make the solver always use read-only matrix views.** This would give
  one signature for all callers and enforce the read-only rule at runtime,
  but every kernel signature and the warm-up would change, and callers
  outside `SolverState` that share the same kernels with writable arrays
  (the API's `_describe_route()` and the overflow planner) would then need
  both the writable and read-only variants warmed.
  Production does not need it today, so the risk outweighs the benefit.
* **Copy read-only inputs in `SolverState`.** Adds an O(n²) copy on every
  solve to fix a benchmark-only type mismatch.
* **A CI wall-clock assertion.** Rejected as brittle on shared runners.

## 8. Remaining limitations and recommendations

* The budget is still a soft target. Non-preemptible stages are listed in §5.
* **Cold-start compile cost moved, not removed.** On a cold cache
  `warmup_solver()` took 8.8 s here (0.17 s once cached). In the container,
  `NUMBA_CACHE_DIR=/tmp/numba` is not a volume, so after an API container
  is recreated, the first isolated worker compiles before it reports ready.
  That counts against the worker's 30 s readiness cap, not the solve budget.
  **Measure this cold start on the Huawei** before relying on it; if it is
  close to 30 s, pre-warming the cache during the image build is a cheap
  follow-up (not done here, to keep this sprint free of Dockerfile changes).
* Any new caller that passes read-only matrices, or a new kernel argument
  type, would need its own warm-up. The production test catches this for
  the paths it covers.
* Measurements are from a cloud container, not pinned hardware.
* Issue #12 can be closed once this is reviewed; this PR only references it.
