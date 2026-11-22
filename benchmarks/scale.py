"""Sprint 10B isolated scale benchmark with hard per-case wall-clock timeouts.

Usage:
  python -m benchmarks.scale --sizes 25 50 100 250 500 1000 \
    --seeds 0 1 2 --profiles capacity time_windows mixed_shift overflow \
    --budget-seconds 3 --case-timeout-seconds 120 \
    --output-json reports/scale.json --output-csv reports/scale.csv

Each scenario runs in its own subprocess. Failures and timeouts remain in
reports and never get silently excluded from denominators. Results are
synthetic and hardware-specific, not real OSRM routing or an optimality claim.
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
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchmarks.fixtures import PROFILES
from benchmarks.run import CaseMetrics, _git_revision


@dataclass
class ScaleOutcome:
    profile: str
    customers: int
    seed: int
    status: str  # ok | timeout | error
    subprocess_wall_seconds: float
    warmup_wall_seconds: float | None = None
    worker_peak_rss_mib_including_warmup: float | None = None
    error: str | None = None
    metrics: dict[str, Any] | None = None


def cpu_details() -> dict[str, Any]:
    """Best-effort machine metadata; never assume fixed GitHub-hosted hardware."""
    model = platform.processor() or None
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    except (FileNotFoundError, PermissionError, OSError):
        pass
    return {
        "cpu_model": model,
        "logical_cpu_count": os.cpu_count(),
        "machine": platform.machine(),
        "platform": platform.platform(),
    }


def run_isolated_case(
    profile: str, size: int, seed: int, *, budget_seconds: float,
    max_iterations: int, case_timeout_seconds: float,
) -> ScaleOutcome:
    if profile not in PROFILES or not 2 <= size <= 1000 or seed < 0:
        raise ValueError("Invalid benchmark case")
    if not math.isfinite(budget_seconds) or budget_seconds <= 0:
        raise ValueError("budget_seconds must be positive and finite")
    if not math.isfinite(case_timeout_seconds) or case_timeout_seconds <= 0:
        raise ValueError("case_timeout_seconds must be positive and finite")
    if max_iterations < 1:
        raise ValueError("max_iterations must be positive")
    # Single-thread BLAS/Numba baseline for more interpretable CPU results.
    # The chosen environment is documented in the report metadata.
    env = dict(os.environ)
    env.update({
        "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1", "NUMBA_NUM_THREADS": "1",
        "PYTHONHASHSEED": "0",
    })
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="routepilot-bench-") as tempdir:
        output = Path(tempdir) / "result.json"
        argv = [
            sys.executable, "-m", "benchmarks.worker",
            "--profile", profile, "--size", str(size),
            "--seed", str(seed),
            "--budget-seconds", str(budget_seconds),
            "--max-iterations", str(max_iterations),
            "--result-file", str(output),
        ]
        try:
            result = subprocess.run(
                argv, env=env, text=True, capture_output=True,
                timeout=case_timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired:
            return ScaleOutcome(
                profile=profile, customers=size, seed=seed,
                status="timeout",
                subprocess_wall_seconds=time.perf_counter() - t0,
                error=f"Whole worker exceeded {case_timeout_seconds:g}s timeout",
            )
        elapsed = time.perf_counter() - t0
        if result.returncode != 0:
            return ScaleOutcome(
                profile=profile, customers=size, seed=seed,
                status="error", subprocess_wall_seconds=elapsed,
                error=f"Worker exit {result.returncode}: {result.stderr[-800:]}",
            )
        try:
            payload = json.loads(output.read_text(encoding="utf-8"))
            if payload["schema_version"] != 1 or payload["case"] != {
                "profile": profile, "customers": size, "seed": seed,
            }:
                raise ValueError("Worker case identifier/schema mismatch")
            data = payload["metrics"]
            verified = CaseMetrics(**data)
            if (
                verified.profile != profile or verified.customers != size
                or verified.seed != seed
                or verified.assigned_customers + verified.unassigned_customers != size
            ):
                raise ValueError("Worker metrics do not match requested case")
            peak = payload["worker_peak_rss_mib_including_warmup"]
            warmup = float(payload["warmup_wall_seconds"])
            if not math.isfinite(warmup) or warmup < 0:
                raise ValueError("Invalid warmup duration")
            if peak is not None and (not math.isfinite(peak) or peak < 0):
                raise ValueError("Invalid worker peak RSS")
            if not math.isfinite(verified.wall_seconds) or verified.wall_seconds < 0:
                raise ValueError("Invalid solver runtime")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return ScaleOutcome(
                profile=profile, customers=size, seed=seed,
                status="error", subprocess_wall_seconds=elapsed,
                error=f"Invalid worker result: {type(exc).__name__}: {str(exc)[:400]}",
            )
        return ScaleOutcome(
            profile=profile, customers=size, seed=seed,
            status="ok", subprocess_wall_seconds=elapsed,
            warmup_wall_seconds=warmup,
            worker_peak_rss_mib_including_warmup=peak, metrics=data,
        )


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * 0.9) - 1]


def summarize(outcomes: list[ScaleOutcome]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, int], list[ScaleOutcome]] = {}
    for row in outcomes:
        groups.setdefault((row.profile, row.customers), []).append(row)
    summary = []
    for (profile, size), group in sorted(groups.items()):
        successes = [x for x in group if x.status == "ok" and x.metrics is not None]
        full = [x for x in successes if x.metrics["overall_feasible"]]
        summary.append({
            "profile": profile, "customers": size,
            "attempted": len(group), "completed": len(successes),
            "timeouts": sum(x.status == "timeout" for x in group),
            "errors": sum(x.status == "error" for x in group),
            "full_feasible": len(full),
            "assigned_routes_feasible": sum(
                bool(x.metrics["assigned_routes_feasible"]) for x in successes
            ),
            "median_solve_wall_seconds_completed_only": _median(
                [float(x.metrics["wall_seconds"]) for x in successes]
            ),
            "p90_solve_wall_seconds_completed_only": _p90(
                [float(x.metrics["wall_seconds"]) for x in successes]
            ),
            "median_subprocess_wall_seconds_completed_only": _median(
                [x.subprocess_wall_seconds for x in successes]
            ),
            "median_worker_peak_rss_mib_completed_only": _median([
                x.worker_peak_rss_mib_including_warmup for x in successes
                if x.worker_peak_rss_mib_including_warmup is not None
            ]),
            # Comparing distance across infeasible/partial assignments would
            # reward leaving orders unserved, so only full feasible cases.
            "median_distance_km_full_feasible_only": _median([
                float(x.metrics["distance_km"]) for x in full
            ]),
            "median_orders_served_completed_only": _median([
                float(x.metrics["assigned_customers"]) for x in successes
            ]),
        })
    return summary


def make_report(
    outcomes: list[ScaleOutcome], *, sizes: list[int], seeds: list[int],
    profiles: list[str], budget_seconds: float, max_iterations: int,
    case_timeout_seconds: float,
) -> dict[str, Any]:
    import numpy
    import numba
    import highspy
    return {
        "schema_version": 1,
        "metadata": {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "revision": _git_revision(),
            "python_version": platform.python_version(),
            "numpy_version": numpy.__version__,
            "numba_version": numba.__version__,
            "highs_version": highspy.Highs().version(),
            "hardware": cpu_details(),
            "profiles": profiles, "sizes": sizes, "seeds": seeds,
            "budget_seconds_per_solve": budget_seconds,
            "max_iterations_per_solve": max_iterations,
            "hard_timeout_seconds_per_worker_including_warmup": case_timeout_seconds,
            "worker_thread_environment": {
                key: "1" for key in (
                    "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
                    "MKL_NUM_THREADS", "NUMBA_NUM_THREADS"
                )
            },
            "matrix_source": "seeded_synthetic_asymmetric_not_osrm",
            "memory_measure": (
                "Max RSS of one fresh worker including imports, warmup, "
                "fixture allocation and solve. NOT solver-exclusive peak."
            ),
            "timing_measure": (
                "solve wall/CPU excludes warmup; subprocess wall includes "
                "Python imports, warmup, fixture and solve"
            ),
            "comparability": (
                "Compare only identical profile, seed, size, pinned code, "
                "budget and hardware. Infeasible/partial routes are never "
                "counted as lower-distance full solutions."
            ),
            "limitations": [
                "No real German road routing or live OSRM validation",
                "Synthetic VRP instances, not Solomon/CVRPLIB",
                "No externally verified best-known cost or optimality gap",
                "No OR-Tools/PyVRP comparison in this milestone",
                "The break model is a scheduling approximation",
                "Timeouts and worker crashes count in attempted denominator",
            ],
        },
        "outcomes": [asdict(x) for x in outcomes],
        "summary": summarize(outcomes),
    }


def save_report(report: dict[str, Any], json_path: Path, csv_path: Path) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8",
    )
    metric_keys = list(CaseMetrics.__dataclass_fields__)
    fields = [
        "profile", "customers", "seed", "status",
        "subprocess_wall_seconds", "warmup_wall_seconds",
        "worker_peak_rss_mib_including_warmup", "error"
    ] + [f"metric_{key}" for key in metric_keys]
    with csv_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for x in report["outcomes"]:
            flat = {key: x.get(key) for key in fields}
            for key in metric_keys:
                flat[f"metric_{key}"] = (
                    x["metrics"].get(key) if x["metrics"] is not None else None
                )
            writer.writerow(flat)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+",
                        default=[25, 50, 100, 250, 500, 1000])
    parser.add_argument("--seeds", type=int, nargs="+", default=[0, 1, 2])
    parser.add_argument("--profiles", nargs="+", choices=PROFILES,
                        default=list(PROFILES))
    parser.add_argument("--budget-seconds", type=float, default=3.0)
    parser.add_argument("--max-iterations", type=int, default=150)
    parser.add_argument("--case-timeout-seconds", type=float, default=120.0)
    parser.add_argument("--output-json", type=Path,
                        default=Path("reports/sprint10b/scale.json"))
    parser.add_argument("--output-csv", type=Path,
                        default=Path("reports/sprint10b/scale.csv"))
    parser.add_argument("--fail-on-errors", action="store_true",
                        help="Exit nonzero if any case times out or errors")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if len(args.sizes) * len(args.seeds) * len(args.profiles) > 240:
        raise SystemExit("Maximum 240 benchmark cases per campaign")
    if (
        not args.sizes or any(n < 2 or n > 1000 for n in args.sizes)
        or not args.seeds or any(seed < 0 for seed in args.seeds)
    ):
        raise SystemExit("Sizes must be 2..1000; seeds must be nonnegative")
    if (
        not math.isfinite(args.budget_seconds) or args.budget_seconds <= 0
        or not math.isfinite(args.case_timeout_seconds)
        or args.case_timeout_seconds <= args.budget_seconds
        or args.max_iterations < 1
    ):
        raise SystemExit("Timeout must exceed positive budget; iterations >= 1")
    outcomes: list[ScaleOutcome] = []
    for profile in args.profiles:
        for size in args.sizes:
            for seed in args.seeds:
                row = run_isolated_case(
                    profile, size, seed, budget_seconds=args.budget_seconds,
                    max_iterations=args.max_iterations,
                    case_timeout_seconds=args.case_timeout_seconds,
                )
                outcomes.append(row)
                metrics = row.metrics or {}
                assigned = metrics.get("assigned_customers", "-")
                print(
                    f"{profile:13s} n={size:4d} seed={seed:3d} "
                    f"status={row.status:7s} assigned={assigned}/{size} "
                    f"solve={metrics.get('wall_seconds', '-')}s "
                    f"peak_worker_RSS={row.worker_peak_rss_mib_including_warmup}MiB",
                    flush=True,
                )
    report = make_report(
        outcomes, sizes=args.sizes, seeds=args.seeds,
        profiles=args.profiles, budget_seconds=args.budget_seconds,
        max_iterations=args.max_iterations,
        case_timeout_seconds=args.case_timeout_seconds,
    )
    save_report(report, args.output_json, args.output_csv)
    errors = sum(x.status != "ok" for x in outcomes)
    print(
        f"Saved {len(outcomes)} attempted cases with {errors} worker "
        f"timeout(s)/error(s) to {args.output_json} and {args.output_csv}",
        flush=True,
    )
    return 1 if errors and args.fail_on_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
