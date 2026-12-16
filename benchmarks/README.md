# RoutePilot DE — Sprint 10A reproducible benchmark harness

This is a **measurement harness**, not a claim that our engine is faster or
better than another solver. All runs use **synthetic asymmetric cost matrices**
with a deterministic seed. They do **not** represent road-level OSRM matrices,
Solomon, CVRPLIB or real German customer data. No commercial dependency is added.

## Run locally

From the repository root with requirements installed:

    python -m benchmarks.run --sizes 25 50 100 --seeds 0 1 2 \
      --profiles capacity time_windows mixed_shift overflow \
      --budget-seconds 2 --max-iterations 150 \
      --output-json reports/sprint10.json --output-csv reports/sprint10.csv

Larger stress workloads are deliberately separate:

    python -m benchmarks.run --sizes 250 500 1000 --seeds 0 1 2 \
      --profiles capacity --budget-seconds 10 --max-iterations 500 \
      --output-json reports/large.json --output-csv reports/large.csv

These are **direct solver workloads**, not the FastAPI route (currently limited
to 250 orders and 30 vehicles). Do not raise API customer limits solely because
a benchmark succeeded without API concurrency and memory-load testing.

CI runs a tiny **smoke benchmark** and uploads its *actual* measured reports.
Smoke data does not establish a production SLA.

## Profiles

| Profile | Goal | Inputs |
| --- | --- | --- |
| capacity | Basic heterogeneous fleet distance quality | No windows, generous shifts |
| time_windows | Customer service windows and flexible depot departure | Wide windows |
| mixed_shift | Different shifts plus modeled working-time breaks | Heterogeneous shifts |
| overflow | Partial service with demand above fleet capacity | Priorities and fixed slots |

The generator creates toy Manhattan-network costs with directed multipliers and
independent duration matrices. Only matrices are passed into the production
solver, preserving the no-geography-in-solver architectural guardrail.

## Metrics and comparison policy

- Case/profile/seed, Python/NumPy/Numba/HiGHS versions and code revision.
- Measured solve-path wall seconds and CPU seconds. First-run JIT compilation
  is excluded when using default warm-up; warm-up time is reported separately.
- Route distance, vehicle count, assigned/unassigned order count.
- True capacity excess, time-window lateness and shift duration excess.
- Assigned-route feasibility separately from overall full-plan feasibility.
- Constructed starting distance and feasibility for full-solver cases.
  An improvement percentage is provided ONLY when both starting and final
  solutions are feasible and cover exactly the same customers.
- Median and nearest-rank p90 wall time from actual seed runs.
- Cumulative process peak RSS *so far* on Unix. This is not a per-case
  memory allocation figure, and native allocation tracking varies by system.

## Limitations

- An infeasible shorter route is **not** evidence of improved optimization.
- Overflow is heuristic and does not guarantee maximum order coverage.
- Performance depends on hardware, Numba/HiGHS versions, background load,
  system scheduling and compute budget. Compare pinned-machine repeated runs.
- No known-best-solution gap, Solomon/CVRPLIB result, OR-Tools or PyVRP
  comparison is claimed. Such comparisons require compatible constraints,
  dataset provenance, licenses, matching cost units and equal compute budgets.
- Existing break planning remains an approximation, not legal certification.
- Actual road accuracy requires self-hosted live OSRM integration.

## Remaining Sprint 10 milestones

1. Run 25/50/100/250/500/1,000-order workloads on a pinned machine.
2. Add appropriate public benchmark adapters with source/provenance documented.
3. Compare licensed open-source baselines against matching objectives and
   constraints; report all infeasible cases rather than filtering them out.
4. Profile Numba neighborhood scans and HiGHS repair for genuine speed/quality
   improvements.
5. Separately test API throughput, concurrent requests, and peak worker memory.


## Sprint 10B: controlled scale measurements (isolated processes)

Small local campaign:

    python -m benchmarks.scale --sizes 25 50 100 --seeds 0 1 2 \
      --profiles capacity time_windows --budget-seconds 2 \
      --case-timeout-seconds 90 --max-iterations 150 \
      --output-json reports/sprint10b/scale.json \
      --output-csv reports/sprint10b/scale.csv

For 25/50/100/250/500/1,000-order campaigns, open
**Actions > Sprint 10B controlled scale benchmarks > Run workflow**
after the Sprint 10B pull request merges into the default branch.
Configure sizes, profiles, seeds and budget. GitHub Actions records dependency
versions and runner kernel and uploads JSON/CSV report artifacts.
No paid solver, OSRM or database is required for these synthetic tests.

The automatic pull-request workflow runs one capacity case each at 25, 50,
100, 250, 500 and 1,000 orders. These are **smoke tests**, not statistically credible
scaling or service-level measurements. Larger campaigns are deliberately
manual to avoid exhausting CI resources.

Each case has a new interpreter and uses the same Sprint 10A run_case()
function. The child warms Numba/HiGHS before measuring solve wall and CPU time.
The parent also records elapsed subprocess time including startup, warm-up,
fixture generation and solve. Peak RSS is the highest value for that WHOLE
worker process including imports and warm-up, not solver-exclusive memory.
OpenBLAS, MKL, OMP and Numba threads are fixed at one in child workers.

A worker is independently terminated after its wall timeout. Every requested
case receives a record with status ok, timeout or error. Timed-out and crashed
runs remain in the attempted denominator; their missing distance numbers do
not count as feasible plans. Full-feasibility distance comparisons include
only completed fully feasible all-customer-assigned cases. Partial overflow
reports focus on fulfilled orders and served distance, not false all-orders
savings. Use --fail-on-errors for CI; manual campaigns retain the report
even when some large instances time out.

Compare multiple seeds under a consistent budget, dependency versions,
hardware and revision. GitHub-hosted runners can vary, so cross-run speedups
are not reliable without a pinned machine.

Remaining Sprint 10 work: correctly licensed public instance adapters,
comparable open-source baselines, focused Numba/HiGHS profiling, and concurrent
API loads. Live OSRM and German working-time compliance remain separate.


## Sprint 10C — optional OR-Tools and PyVRP reference comparison

External reference solvers are BENCHMARK-ONLY, not part of RoutePilot's backend
or app/solver/ implementation. The optional versions in
requirements-benchmark-optional.txt are:
- OR-Tools 9.15.6755, Apache-2.0, https://github.com/google/or-tools
- PyVRP 0.14.1, MIT, https://github.com/PyVRP/PyVRP
Review each library's transitive dependencies and license obligations before
redistribution. Neither package replaces highspy or numba.

Install the optional dependencies in a local benchmark environment only:

    python -m pip install -r requirements.txt
    python -m pip install -r requirements-benchmark-optional.txt

Run a comparable simple CVRP comparison:

    python -m benchmarks.compare --sizes 12 25 50 --seeds 0 1 2 \
      --solvers routepilot ortools pyvrp \
      --budget-seconds 2 --timeout-seconds 90 --fail-on-errors \
      --output-json reports/sprint10c/compare.json \
      --output-csv reports/sprint10c/compare.csv

A separate GitHub Actions workflow called "Sprint 10C CVRP reference comparison"
can run a configurable multi-seed campaign after this branch is merged.

### What IS comparable?

- Each solver receives the same synthetic *asymmetric* distance matrix,
  rounded once to integral metres BEFORE solving.
- Exactly the same mandatory customers and integer per-vehicle capacities.
- Same number of vehicles, one depot, distance-only objective.
- Same search-budget parameter per solver. Worker startup/model-build and
  search times are measured separately; algorithm-internal stopping can vary.
- RoutePilot, OR-Tools and PyVRP are each checked using an independent
  route verifier (vehicle slot, exact customer coverage, capacity, directed
  distance from the shared matrix).
- Result status is explicit: ok, no_solution, timeout or error. Invalid output
  is an error, never counted as a valid solution.

### What is NOT comparable yet?

- Time windows, shifts, breaks, departure optimization, service duration,
  priority-based overflow, legal compliance, road network quality and
  multi-depot features are not part of this first reference comparison.
- Failing to return a solution does not mathematically prove infeasibility.
- Distance differences are relative to the **best actually observed
  valid complete solution** among engines for the SAME size and seed;
  these are NOT optimality gaps, benchmark record gaps or proof of quality.
- If only one engine has a valid solution, the best-observed percentage is
  suppressed because no comparison exists.
- All reports identify seed, CPU environment, dependencies, measured setup/
  solve/worker time and results. Worker peak RSS includes imports and JIT.
- The CI smoke case is deliberately tiny; do not market it as superiority or
  use it to extrapolate 1,000-order customer performance.

Next: public CVRPLIB/Solomon adapters with documented unit normalization
and constraints, then OR-Tools/PyVRP time-window variants, algorithm profiling,
and actual API concurrency testing. The benchmark-only dependencies are NOT
approved to be imported by app/solver/.


### Budget-compliant reference comparison

The initial reference smoke exposed a benchmark warm-up issue: RoutePilot's
generic warmup did not compile its fixed-fleet CVRP signature, so 0.5-second
benchmark cases initially reported 1.8–5.8 seconds spent in the solve.
The worker now primes the matching fixed-fleet Numba path BEFORE timing a
real case, and reports the time spent warming.

Every result records budget_compliant. A soft allowance of the larger of
50 ms and 10% of the requested search budget tolerates minor scheduling
overheads. Over-budget solutions still appear as valid route solutions
but cannot set best-observed distance or enter equal-budget percentage
comparisons. Record the count of overruns explicitly. End-to-end worker
startup, import and JIT compilation costs are separately visible in the
whole-worker wall time and RSS. Run comparisons only after checking both
feasible coverage and budget adherence.


## Sprint 10D — instrumented optimization phases

Run the existing 10C comparison with fixed seed/budget and summarize real
RoutePilot phase timings:

    python -m benchmarks.compare --sizes 8 12 25 --seeds 0 1 2 \
      --solvers routepilot ortools pyvrp --budget-seconds 0.5 \
      --timeout-seconds 90 --output-json reports/sprint10d/compare.json \
      --output-csv reports/sprint10d/compare.csv
    python -m benchmarks.phase_diagnostics \
      --input reports/sprint10d/compare.json \
      --output reports/sprint10d/phase-diagnostics.json

The CI optional solver job automatically writes phase-diagnostics.json
next to the benchmark JSON and CSV artifacts. Values come from the *actual*
production solve path, not a substitute toy or clock estimate.

EngineStats measures construction, initial repair, oscillator setup, Phase 1
inclusive, summed and longest local-search step, finalization, repair and
end-to-end budget overrun. Phase 1 step timings overlap Phase 1 inclusive
and some repairs overlap initial repair, Phase 1 or finalization; **do not
add these overlapping times as independent stage durations**.

The configured solve budget remains **soft**: Python checks its deadline
before running each compiled neighborhood scan; an ongoing Numba scan does
not poll for cancellation. Construction and solver setup are similarly not
preemptible. Accurate telemetry is not proof that timeout enforcement is
fixed. A hard production SLA requires asynchronous worker isolation,
monitoring and cancellation design, which belong to later SaaS sprints.

Repeated tests on pinned hardware are still needed for reliable root-cause
analysis. Neither the presence of timings nor passing CI demonstrates that
RoutePilot outperforms OR-Tools/PyVRP or achieves global optimality.


## Sprint 10E — concurrent FastAPI request and MIP-stage measurements

Use the synthetic, **offline, in-process** ASGI concurrency harness:

    python -m benchmarks.api_load \
      --orders 20 --seed 42 \
      --concurrencies 1 2 4 --requests-per-level 8 \
      --solver-budget 0.25 --max-iterations 40 \
      --fail-on-errors \
      --output-json reports/sprint10e/load.json \
      --output-csv reports/sprint10e/load.csv

The benchmark runs the real FastAPI validation, offline routing matrix,
optimization, response serialization and SQLite persistence using the
httpx ASGITransport client. It isolates every campaign in a temporary
SQLite database. It does NOT connect to real OSRM or make real HTTP
network requests. Source addresses are synthetic Munich-area points,
NOT real customer data.

The JSON/CSV report exposes each status code, outcome, response integrity,
per-request end-to-end latency, solver-reported solve time, throughput and
p50/p95/p99 latency. The verifier rejects missing/duplicated order IDs,
non-dispatchable navigation links, capacity inconsistencies reported as
feasible and mismatched served distance. A failed response is included
in attempted requests, not quietly excluded from latency statistics.

For a bigger controlled run after the PR is merged, use GitHub Actions:
"Sprint 10E controlled API concurrency benchmark", with configurable
order count, concurrency and requests per level. A tiny one-seed smoke
load is also part of regular PR CI. Run larger campaigns only on
controlled hardware; GitHub-hosted runners are variable.

**This is not a production load test.** ASGITransport runs in process,
not through uvicorn, reverse proxy, network/TLS, external OSRM, managed
database, queues, authentication or a multi-tenant setup. An async timeout
cannot hard-preempt an already-running Numba/HiGHS call. Compare concurrency
levels on the same machine, with a pinned revision and multiple repetitions;
do not promise production RPS, SLA or latency based on these results.

### Repair breakdown

Sprint 10D found 1.322 seconds of Phase 2 repair in a nominal
0.5-second 12-order test, versus 0.006 seconds summed local search steps.
Sprint 10E instruments each MIP repair round as:
- precompute_cost_benefit() (Numba JIT cost may occur here)
- HiGHS model construction
- Highs() object/options/passModel setup
- greedy warm-start creation/setSolution
- h.run() (the actual solver time limit)
- postprocessing and state revalidation

EngineStats aggregates all rounds and the compare/phase_diagnostics
reports now record the actual stages. Timings contain no fabricated
benchmarks, and their total can differ from overall repair wall time
because additional evaluation and orchestration occurs outside these
sub-stages.

**Sprint 22D root cause (docs/SPRINT22D.md):** the 12-order overrun was
Numba compiling `_cost_benefit_kernel` for the read-only fixture duration
matrix inside the first timed repair; `warm_routepilot_benchmark()` covers
it and `tests/test_solver_deadline.py` guards it without timing thresholds.

**Issue #12 is not closed:** the nominal solve limit remains soft;
future changes need a measured root cause, safe cancellation and
regression evidence. The complete multi-seed scale series, live OSRM
validation, comparable VRPTW reference results and production concurrency
testing remain outstanding.


## Sprint 19C — Local hardware acceptance

See [the disposable regional campaign and operator checklist](../docs/SPRINT19C.md).
The opt-in runner reuses the real-road and sustained-load harnesses; no actual
hardware capacity or SLA is established by its synthetic unit tests.
