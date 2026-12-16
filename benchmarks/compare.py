"""Optional Sprint 10C capacity-only CVRP comparison, with process isolation.

Example:
 python -m benchmarks.compare --sizes 12 25 --seeds 0 1 \
   --solvers routepilot ortools pyvrp --budget-seconds 1 \
   --timeout-seconds 45 --output-json reports/compare.json \
   --output-csv reports/compare.csv --fail-on-errors

Each engine receives *the same rounded asymmetric integer matrix*, demands,
vehicle capacities and distance-only objective. Feasibility is independently
verified. "Best observed" is NOT a known best / proven optimum. This does
not compare time windows, shifts, German ArbZG breaks or overflow.
"""
from __future__ import annotations

import argparse
import csv
import importlib.metadata
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchmarks.baselines import SOLVERS, validate_result
from benchmarks.fixtures import make_case
from benchmarks.run import _git_revision, process_peak_rss_mib


@dataclass
class Observation:
    solver: str
    customers: int
    seed: int
    status: str
    # ok: valid complete route set; no_solution: no verified feasible route;
    # error: exception/invalid result; timeout: worker hard wall timeout.
    distance_km: float | None
    setup_seconds: float | None
    solve_seconds: float | None
    worker_wall_seconds: float
    worker_peak_rss_mib_including_warmup: float | None
    error: str | None = None
    budget_compliant: bool | None = None
    warmup_seconds: float | None = None
    engine_profile: dict | None = None


def warm_routepilot_benchmark() -> None:
    """Benchmark-only RoutePilot warm-up, run outside the timed solve.

    Sprint 22D (issue #12): the fixtures mark matrices read-only, which is a
    distinct Numba type from the writable matrices production passes in.
    Without this warm-up the first HiGHS repair inside a timed solve
    compiles `_cost_benefit_kernel` for the read-only signature (about
    1-1.5 s on a cold cache). tests/test_solver_deadline.py guards it.
    """
    # Generic warmup_solver() compiles flexible-fleet kernels only.
    # Explicitly warm the *fixed heterogeneous CVRP signature* too,
    # so Numba compilation is not misreported as route search latency.
    from benchmarks.baselines import solve_routepilot
    # Small budgets may end before the Numba neighborhood scanner is
    # ever invoked. This warm-up gets an actual fixed-fleet search into
    # the scanner and MIP repair paths before we start the timed solve.
    solve_routepilot(make_case(12, 1731, "capacity"), 1.0)
    # Explicitly compile the fixed-fleet, precomputed-MIP cost kernel
    # against the read-only duration matrix supplied by benchmark
    # fixtures. Generic solver warmup can reach zero repair calls and
    # leave this specialization cold until the measured 12-order case.
    # This independent, deliberately overloaded toy state contains
    # NO actual benchmark result; it only warms the Numba signature.
    from benchmarks.baselines import normalized_cvrp
    from app.solver.state import SolverState
    from app.solver.mip_repair import precompute_cost_benefit
    import numpy as np
    warm_case = make_case(12, 1731, "capacity")
    distance, warm_demands, capacities = normalized_cvrp(warm_case)
    warm_demands = warm_demands.astype(np.float64)
    warm_demands[1] = .75 * capacities[0]
    warm_demands[2] = .75 * capacities[0]
    toy = SolverState(
        distance.astype(np.float64), warm_case.duration_matrix,
        warm_demands, np.zeros(warm_case.size + 1),
        float(capacities[0]), 1e9,
        route_capacities=capacities,
        route_shift_limits=[1e9] * len(capacities),
        routes=[[0, 1, 2, 0]] + [[0, 0] for _ in capacities[1:]],
    )
    precompute_cost_benefit(toy)


def _worker(args: argparse.Namespace) -> int:
    case = make_case(args.size, args.seed, "capacity")
    start = time.perf_counter()
    warmup_start = time.perf_counter()
    if args.solver == "routepilot":
        warm_routepilot_benchmark()
    warmup = time.perf_counter() - warmup_start
    result = SOLVERS[args.solver](case, args.budget_seconds)
    is_valid, km = validate_result(case, result)
    observation = Observation(
        solver=args.solver, customers=args.size, seed=args.seed,
        status="ok" if is_valid else "no_solution",
        distance_km=km,
        setup_seconds=result.setup_seconds,
        solve_seconds=result.solve_seconds,
        worker_wall_seconds=time.perf_counter() - start,
        worker_peak_rss_mib_including_warmup=process_peak_rss_mib(),
        # An allowance covers minimal process-scheduling overhead, but
        # multi-second overruns remain explicitly disqualified from
        # equal-budget quality comparisons.
        budget_compliant=result.solve_seconds <= args.budget_seconds + max(
            0.05, 0.1 * args.budget_seconds,
        ),
        warmup_seconds=warmup,
        engine_profile=result.engine_profile,
    )
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(asdict(observation), allow_nan=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return 0


def _run_one(
    solver: str, size: int, seed: int, budget_seconds: float,
    timeout_seconds: float,
) -> Observation:
    if solver not in SOLVERS or not 2 <= size <= 1000 or seed < 0:
        raise ValueError("Invalid comparison case")
    env = dict(os.environ)
    env.update({
        "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1", "NUMBA_NUM_THREADS": "1",
        "PYTHONHASHSEED": "0",
    })
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="routepilot-compare-") as tmp:
        output = Path(tmp) / "worker.json"
        cmd = [
            sys.executable, "-m", "benchmarks.compare", "--worker",
            "--solver", solver, "--size", str(size), "--seed", str(seed),
            "--budget-seconds", str(budget_seconds),
            "--output-json", str(output),
        ]
        try:
            process = subprocess.run(
                cmd, env=env, text=True, capture_output=True,
                timeout=timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired:
            return Observation(
                solver, size, seed, "timeout", None, None, None,
                time.perf_counter() - start, None,
                f"Whole worker timed out after {timeout_seconds:g}s",
            )
        elapsed = time.perf_counter() - start
        if process.returncode != 0:
            return Observation(
                solver, size, seed, "error", None, None, None, elapsed, None,
                f"Worker exit {process.returncode}: {process.stderr[-700:]}",
            )
        try:
            payload = json.loads(output.read_text(encoding="utf-8"))
            record = Observation(**payload)
            if (record.solver, record.customers, record.seed) != (solver, size, seed):
                raise ValueError("Wrong engine/case in worker output")
            if record.status not in ("ok", "no_solution"):
                raise ValueError("Invalid status")
            for key in (record.setup_seconds, record.solve_seconds, record.worker_wall_seconds):
                if key is None or not math.isfinite(key) or key < 0:
                    raise ValueError("Missing or invalid timings")
            if not isinstance(record.budget_compliant, bool):
                raise ValueError("Missing budget compliance measurement")
            if (record.warmup_seconds is None or
                not math.isfinite(record.warmup_seconds) or record.warmup_seconds < 0):
                raise ValueError("Missing warmup duration")
            if record.engine_profile is not None:
                if solver != "routepilot" or not isinstance(record.engine_profile, dict):
                    raise ValueError("Unexpected engine profile")
                if not all(
                    isinstance(v, (int, float, bool, str))
                    for v in record.engine_profile.values()
                ):
                    raise ValueError("Non-scalar engine profile")
            if record.status == "ok":
                if record.distance_km is None or not math.isfinite(record.distance_km):
                    raise ValueError("Missing or nonfinite distance")
            elif record.distance_km is not None:
                raise ValueError("No-solution must not report distance")
            if (record.worker_peak_rss_mib_including_warmup is not None
                and (not math.isfinite(record.worker_peak_rss_mib_including_warmup)
                     or record.worker_peak_rss_mib_including_warmup < 0)):
                raise ValueError("Invalid RSS")
            record.worker_wall_seconds = elapsed
            return record
        except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
            return Observation(
                solver, size, seed, "error", None, None, None, elapsed, None,
                f"Invalid worker output: {type(exc).__name__}: {exc}",
            )


def evaluate(observations: list[Observation]) -> tuple[list[dict], list[dict]]:
    """Use per-instance best *observed valid solution*, not known optimum."""
    by_case: dict[tuple[int, int], list[Observation]] = {}
    by_group: dict[tuple[str, int], list[Observation]] = {}
    for record in observations:
        by_case.setdefault((record.customers, record.seed), []).append(record)
        by_group.setdefault((record.solver, record.customers), []).append(record)
    detail: list[dict] = []
    for (size, seed), records in sorted(by_case.items()):
        feasible = [x.distance_km for x in records
                    if x.status == "ok" and x.budget_compliant is True
                    and x.distance_km is not None]
        best = min(feasible) if feasible else None
        valid_count = len(feasible)
        for obs in records:
            row = asdict(obs)
            row["best_observed_distance_km"] = best
            # Do not call this an optimality gap. Includes only successfully
            # validated complete solutions from this exact same case.
            row["difference_to_best_observed_pct"] = (
                100. * (obs.distance_km / best - 1.)
                if (valid_count >= 2 and obs.status == "ok"
                    and obs.budget_compliant is True
                    and best is not None and best > 0) else None
            )
            row["number_of_valid_solvers_for_case"] = valid_count
            detail.append(row)
    summary: list[dict] = []
    for (solver, size), records in sorted(by_group.items()):
        matching = [x for x in detail
                    if x["solver"] == solver and x["customers"] == size]
        good = [x for x in matching if x["status"] == "ok"]
        def median(items):
            return statistics.median(items) if items else None
        summary.append({
            "solver": solver, "customers": size, "attempts": len(records),
            "feasible_completed": len(good),
            "feasible_budget_compliant": sum(
                x["budget_compliant"] is True for x in good
            ),
            "budget_overruns": sum(
                x.budget_compliant is False for x in records
            ),
            "no_solution": sum(x.status == "no_solution" for x in records),
            "errors": sum(x.status == "error" for x in records),
            "timeouts": sum(x.status == "timeout" for x in records),
            "median_valid_distance_km": median([x["distance_km"] for x in good]),
            "median_setup_seconds": median([x["setup_seconds"] for x in good]),
            "median_solve_seconds": median([x["solve_seconds"] for x in good]),
            "median_total_worker_seconds": median([x.worker_wall_seconds for x in records]),
            "comparable_case_count": sum(
                x["difference_to_best_observed_pct"] is not None for x in matching
            ),
            "median_diff_to_best_observed_pct": median([
                x["difference_to_best_observed_pct"] for x in matching
                if x["difference_to_best_observed_pct"] is not None
            ]),
        })
    return detail, summary


def _version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def report(observations: list[Observation], budget: float, timeout: float) -> dict:
    detail, summary = evaluate(observations)
    return {
        "schema_version": 1,
        "metadata": {
            "utc": datetime.now(timezone.utc).isoformat(),
            "revision": _git_revision(),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "cpu": platform.processor(),
            "versions": {x: _version(x) for x in ("numpy", "numba", "highspy", "ortools", "pyvrp")},
            "distance_matrix": "identical_rounded_asymmetric_integer_metre_costs",
            "constraints": "CVRP_capacity_only_no_shift_windows_breaks_or_overflow",
            "budget_seconds_per_solve": budget,
            "hard_timeout_seconds_per_worker": timeout,
            "wall_clock": "setup+solve within worker; total worker includes imports/warmup",
            "worker_peak_rss": "whole process incl imports, model and JIT warmup",
            "comparison": "best_observed_among_budget_compliant_valid_completions_not_known_optimal",
            "budget_compliance_tolerance": "max(0.05 seconds, 10% of requested solve budget)",
            "routepilot_engine_profile": "Measured phase timings, step duration, repair and soft budget overrun for each RoutePilot solve",
            "limitations": [
                "No real road data, service windows, driver breaks or shift limits",
                "OR-Tools and PyVRP are optional benchmarking dependencies",
                "Different algorithms may use runtime budgets differently",
                "Over-budget solutions are recorded but excluded from distance comparisons",
                "No global optimality guarantee or statistically significant speed claim",
                "Each solver gets the same rounded matrix, mandatory orders and capacities",
                "No-solution does not establish mathematical infeasibility",
            ],
        },
        "results": detail, "summary": summary,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--solvers", nargs="+", choices=tuple(SOLVERS),
                   default=list(SOLVERS))
    p.add_argument("--sizes", nargs="+", type=int, default=[12, 25, 50])
    p.add_argument("--seeds", nargs="+", type=int, default=[0, 1, 2])
    p.add_argument("--budget-seconds", type=float, default=1.)
    p.add_argument("--timeout-seconds", type=float, default=45.)
    p.add_argument("--output-json", type=Path, default=Path("reports/sprint10c.json"))
    p.add_argument("--output-csv", type=Path, default=Path("reports/sprint10c.csv"))
    p.add_argument("--fail-on-errors", action="store_true")
    # Worker-only: do not expose as production optimization endpoint.
    p.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--solver", choices=tuple(SOLVERS), help=argparse.SUPPRESS)
    p.add_argument("--size", type=int, help=argparse.SUPPRESS)
    p.add_argument("--seed", type=int, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if not math.isfinite(args.budget_seconds) or args.budget_seconds <= 0:
        p.error("budget must be finite and positive")
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= args.budget_seconds:
        p.error("whole-worker timeout must exceed the solver budget")
    if args.worker:
        if args.solver is None or args.size is None or args.seed is None:
            p.error("Worker requires engine, size and seed")
        return _worker(args)
    if (not args.sizes or any(not 2 <= x <= 1000 for x in args.sizes)
        or not args.seeds or any(x < 0 for x in args.seeds)):
        p.error("size 2..1000 and nonnegative seeds required")
    if len(args.solvers) * len(args.sizes) * len(args.seeds) > 180:
        p.error("Maximum 180 worker cases")
    observations: list[Observation] = []
    for size in args.sizes:
        for seed in args.seeds:
            for solver in args.solvers:
                outcome = _run_one(solver, size, seed,
                                   args.budget_seconds, args.timeout_seconds)
                observations.append(outcome)
                print(f"{solver:10s} n={size:4d} seed={seed:3d} "
                      f"{outcome.status:11s} distance={outcome.distance_km} "
                      f"solve={outcome.solve_seconds}s", flush=True)
    payload = report(observations, args.budget_seconds, args.timeout_seconds)
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_csv.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(
        json.dumps(payload, allow_nan=False, indent=2) + "\n", encoding="utf-8",
    )
    fields = list(Observation.__dataclass_fields__) + [
        "best_observed_distance_km", "difference_to_best_observed_pct",
        "number_of_valid_solvers_for_case",
    ]
    with args.output_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(payload["results"])
    failures = sum(x.status in ("error", "timeout") for x in observations)
    print(f"Recorded {len(observations)} attempts, {failures} worker errors/timeouts")
    return 1 if failures and args.fail_on_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
