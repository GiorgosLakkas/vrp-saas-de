"""Offline performance and solution-quality benchmark runner.

Run: python -m benchmarks.run --sizes 25 50 100 --seeds 0 1 2 \
    --profiles capacity time_windows mixed_shift overflow \
    --output-json reports/sprint10.json --output-csv reports/sprint10.csv

This runner reports measurements; it does not invent published solver gaps,
compare against an unrun external optimizer, or imply legal compliance.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from app.services.overflow import plan_heterogeneous_overflow
from app.solver.engine import EngineConfig, SolverEngine, warmup_solver
from app.solver.local_search import Phase1Config
from app.solver.state import SolverState
from benchmarks.fixtures import PROFILES, BenchmarkCase, make_case


@dataclass
class CaseMetrics:
    profile: str
    customers: int
    seed: int
    vehicles_available: int
    vehicles_used: int
    assigned_customers: int
    unassigned_customers: int
    full_assignment: bool
    assigned_routes_feasible: bool
    overall_feasible: bool
    distance_km: float
    initial_distance_km: float | None
    initial_feasible: bool | None
    comparable_improvement_pct: float | None
    capacity_excess: float
    lateness_seconds: float
    shift_excess_seconds: float
    wall_seconds: float
    cpu_seconds: float
    iterations: int | None
    stopped_by: str
    process_peak_rss_mib_so_far: float | None


def process_peak_rss_mib() -> float | None:
    """Cumulative process high-water RSS; NOT a per-case memory measurement."""
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS returns bytes, Linux returns KiB.
        return float(rss) / (1024 * 1024 if sys.platform == "darwin" else 1024)
    except (ImportError, OSError, AttributeError):
        return None


def verify_state(case: BenchmarkCase, state: SolverState, unassigned: list[int]) -> None:
    """Independently verify customer partition and matrix distance accounting.

    True capacity/shift/window feasibility is reported separately because
    a heuristic can legitimately fail to find a feasible full assignment.
    """
    n = case.size
    expected = set(range(1, n + 1))
    assigned: list[int] = []
    total_distance = 0.0
    if len(state.routes) > len(case.capacities):
        raise AssertionError("More active slots than physical vehicles")
    for slot, route in enumerate(state.routes):
        if len(route) < 2 or route[0] != 0 or route[-1] != 0:
            raise AssertionError("Route is missing depot endpoints")
        for node in route[1:-1]:
            if not 1 <= node <= n:
                raise AssertionError(f"Customer index {node} outside scenario")
            assigned.append(node)
        total_distance += sum(
            float(case.distance_matrix[u, v])
            for u, v in zip(route[:-1], route[1:])
        ) if len(route) > 2 else 0.0
        if len(route) > 2 and not (
            case.departure_min - 1e-6 <= state.route_departures[slot]
            <= case.departure_max + 1e-6
        ):
            raise AssertionError("Route departure outside configured bounds")
    if len(assigned) != len(set(assigned)):
        raise AssertionError("Duplicate customer in routes")
    if len(unassigned) != len(set(unassigned)):
        raise AssertionError("Duplicate unassigned customer")
    if set(assigned) & set(unassigned):
        raise AssertionError("Customer both assigned and unassigned")
    if set(assigned) | set(unassigned) != expected:
        raise AssertionError("Lost customer in benchmark assignment")
    if not math.isclose(
        total_distance, state.routing_distance_cost, abs_tol=1e-5, rel_tol=1e-9
    ):
        raise AssertionError("Solver distance disagrees with raw asymmetric matrix")
    if any(
        not math.isfinite(value) for value in (
            total_distance, state.total_cost, state.total_time_window_violation,
            state.total_duration_excess, state.true_capacity_excess()
        )
    ):
        raise AssertionError("Nonfinite solution diagnostics")

    if state.is_feasible():
        for slot, route in enumerate(state.routes):
            if len(route) <= 2:
                continue
            if (
                state.route_loads[slot] > case.capacities[slot] + 1e-6
                or state.route_durations[slot] > case.shift_limits[slot] + 1e-6
                or state.route_tw_violations[slot] > 1e-6
            ):
                raise AssertionError("Feasible solution violates vehicle constraints")


def run_case(
    case: BenchmarkCase, *, budget_seconds: float = 2.0,
    max_iterations: int = 150,
) -> CaseMetrics:
    """Measure one actual solve. Each invocation constructs a fresh solver."""
    if not math.isfinite(budget_seconds) or budget_seconds <= 0:
        raise ValueError("budget_seconds must be finite and > 0")
    if max_iterations < 1:
        raise ValueError("max_iterations must be >= 1")

    wall_start = time.perf_counter()
    cpu_start = time.process_time()
    if case.profile == "overflow":
        outcome = plan_heterogeneous_overflow(
            case.distance_matrix, case.duration_matrix, case.demands,
            case.service_times, case.earliest, case.latest,
            case.capacities, case.shift_limits, case.priorities,
            case.breaks, case.departure_min, case.departure_max,
            time.perf_counter() + budget_seconds,
            max_refinement_moves=min(12, max_iterations),
        )
        state, unassigned = outcome.state, outcome.unassigned
        initial_distance = initial_feasible = iterations = None
        stopped_by = ("budget_exhausted" if outcome.budget_exhausted
                      else "heuristic_completed")
    else:
        engine = SolverEngine(
            case.distance_matrix, case.duration_matrix, case.demands,
            case.service_times, case.capacities[0], max(case.shift_limits),
            earliest_arrival=case.earliest, latest_arrival=case.latest,
            route_capacities=case.capacities,
            route_shift_limits=case.shift_limits,
            departure_min=case.departure_min,
            departure_max=case.departure_max,
            config=EngineConfig(
                time_budget_seconds=budget_seconds,
                max_iterations=max_iterations,
                phase1=Phase1Config(seed=case.seed),
                enforce_arbzg_breaks=case.breaks,
            ),
        )
        state = engine.solve()
        unassigned = []
        initial_distance = float(engine.stats.initial_distance) / 1000.0
        initial_feasible = bool(engine.stats.initial_feasible)
        iterations = engine.stats.iterations
        stopped_by = engine.stats.stopped_by

    wall_seconds = time.perf_counter() - wall_start
    cpu_seconds = time.process_time() - cpu_start
    # Do not silently claim feasibility on a partial assignment. A
    # partial-served plan can be valid for dispatch yet incomplete overall.
    verify_state(case, state, unassigned)
    assigned_feasible = state.is_feasible()
    overall_feasible = assigned_feasible and not unassigned
    distance_km = state.routing_distance_cost / 1000.0
    improvement = None
    if (
        initial_feasible and overall_feasible
        and initial_distance is not None and initial_distance > 0
    ):
        improvement = 100 * (initial_distance - distance_km) / initial_distance
    return CaseMetrics(
        profile=case.profile, customers=case.size, seed=case.seed,
        vehicles_available=len(case.capacities),
        vehicles_used=sum(len(route) > 2 for route in state.routes),
        assigned_customers=case.size - len(unassigned),
        unassigned_customers=len(unassigned),
        full_assignment=not unassigned,
        assigned_routes_feasible=assigned_feasible,
        overall_feasible=overall_feasible,
        distance_km=float(distance_km),
        initial_distance_km=initial_distance,
        initial_feasible=initial_feasible,
        comparable_improvement_pct=improvement,
        capacity_excess=float(state.true_capacity_excess()),
        lateness_seconds=float(state.total_time_window_violation),
        shift_excess_seconds=float(state.total_duration_excess),
        wall_seconds=wall_seconds, cpu_seconds=cpu_seconds,
        iterations=iterations, stopped_by=stopped_by,
        process_peak_rss_mib_so_far=process_peak_rss_mib(),
    )


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(0.90 * len(ordered)) - 1]


def summarize(rows: list[CaseMetrics]) -> list[dict]:
    """Aggregate only compatible profiles/sizes; keep infeasibility visible."""
    groups: dict[tuple[str, int], list[CaseMetrics]] = {}
    for row in rows:
        groups.setdefault((row.profile, row.customers), []).append(row)
    result = []
    for (profile, size), entries in sorted(groups.items()):
        feasible = [x for x in entries if x.overall_feasible]
        comparable = [
            x.comparable_improvement_pct
            for x in entries if x.comparable_improvement_pct is not None
        ]
        result.append({
            "profile": profile, "customers": size, "runs": len(entries),
            "overall_feasible_runs": len(feasible),
            "assigned_routes_feasible_runs": sum(
                x.assigned_routes_feasible for x in entries
            ),
            "median_wall_seconds": _median([x.wall_seconds for x in entries]),
            "p90_wall_seconds": _p90([x.wall_seconds for x in entries]),
            "median_distance_km_feasible_only": _median(
                [x.distance_km for x in feasible]
            ),
            "median_assigned_customers": _median(
                [float(x.assigned_customers) for x in entries]
            ),
            "comparable_distance_improvement_samples": len(comparable),
            "median_comparable_distance_improvement_pct": _median(comparable),
        })
    return result


def _git_revision() -> str | None:
    if os.environ.get("GITHUB_SHA"):
        return os.environ["GITHUB_SHA"]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True,
            text=True, check=True, timeout=2,
        )
        return result.stdout.strip() or None
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None


def make_report(
    rows: list[CaseMetrics], *, budget_seconds: float, max_iterations: int,
    warmup_seconds: float | None,
) -> dict:
    import numba
    import highspy
    return {
        "schema_version": 1,
        "metadata": {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "revision": _git_revision(),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "numpy_version": np.__version__,
            "numba_version": numba.__version__,
            "highs_version": highspy.Highs().version(),
            "budget_seconds_per_case": budget_seconds,
            "max_iterations_per_case": max_iterations,
            "warmup_wall_seconds": warmup_seconds,
            "matrix_source": "synthetic_asymmetric_not_real_roads",
            "comparison_policy": (
                "Distance improvement only when both initial and final "
                "assignments are feasible and cover the same customers"
            ),
            "rss_policy": (
                "Process-wide cumulative peak RSS sampled after each case; "
                "NOT per-case allocation or total native-memory accounting"
            ),
            "limitations": [
                "Heuristic output is not a certified global optimum",
                "Synthetic data is not Solomon/CVRPLIB or live OSRM",
                "Runs can vary with CPU, Numba, HiGHS, OS and system load",
                "No external baseline or optimality gap is computed",
                "Feasibility is assessed under the current approximate break model",
            ],
        },
        "cases": [asdict(row) for row in rows],
        "summary": summarize(rows),
    }


def save_report(report: dict, json_path: Path | None, csv_path: Path | None) -> None:
    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
        )
    if csv_path:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        fields = list(CaseMetrics.__dataclass_fields__)
        with csv_path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            writer.writerows(report["cases"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[25, 50, 100])
    parser.add_argument("--seeds", nargs="+", type=int, default=[0, 1, 2])
    parser.add_argument("--profiles", nargs="+", choices=PROFILES,
                        default=list(PROFILES))
    parser.add_argument("--budget-seconds", type=float, default=2.0)
    parser.add_argument("--max-iterations", type=int, default=150)
    parser.add_argument("--no-warmup", action="store_true")
    parser.add_argument("--output-json", type=Path, default=Path("reports/sprint10.json"))
    parser.add_argument("--output-csv", type=Path, default=Path("reports/sprint10.csv"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.sizes or any(n < 2 or n > 1000 for n in args.sizes):
        raise SystemExit("sizes must be between 2 and 1000")
    if not args.seeds or any(seed < 0 for seed in args.seeds):
        raise SystemExit("seeds must be nonnegative")
    if not math.isfinite(args.budget_seconds) or args.budget_seconds <= 0:
        raise SystemExit("budget-seconds must be finite and positive")
    if args.max_iterations < 1:
        raise SystemExit("max-iterations must be positive")

    warmup_seconds = None
    if not args.no_warmup:
        start = time.perf_counter()
        warmup_solver()
        warmup_seconds = time.perf_counter() - start

    rows: list[CaseMetrics] = []
    for profile in args.profiles:
        for size in args.sizes:
            for seed in args.seeds:
                case = make_case(size, seed, profile)
                measured = run_case(
                    case, budget_seconds=args.budget_seconds,
                    max_iterations=args.max_iterations,
                )
                rows.append(measured)
                print(
                    f"{profile:13s} n={size:4d} seed={seed:3d} "
                    f"assigned={measured.assigned_customers:4d}/{size} "
                    f"feasible={measured.overall_feasible!s:5s} "
                    f"distance={measured.distance_km:9.2f} km "
                    f"wall={measured.wall_seconds:7.3f}s",
                    flush=True,
                )
    report = make_report(
        rows, budget_seconds=args.budget_seconds,
        max_iterations=args.max_iterations, warmup_seconds=warmup_seconds,
    )
    save_report(report, args.output_json, args.output_csv)
    print(f"Saved {len(rows)} measured cases to {args.output_json} and {args.output_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
