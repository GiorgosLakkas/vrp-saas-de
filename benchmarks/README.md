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
