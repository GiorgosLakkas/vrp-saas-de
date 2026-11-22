"""Single-case, isolated benchmark worker.

This entry point is invoked by benchmarks.scale, not the public API.
A fresh Python process is used for each case so ru_maxrss represents that
worker's peak RSS including imports, warm-up, fixtures and solver execution.
It is NOT a pure solver-only allocation figure.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import asdict
from pathlib import Path

from app.solver.engine import warmup_solver
from benchmarks.fixtures import PROFILES, make_case
from benchmarks.run import process_peak_rss_mib, run_case


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, required=True)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--budget-seconds", type=float, required=True)
    parser.add_argument("--max-iterations", type=int, required=True)
    parser.add_argument("--result-file", type=Path, required=True)
    args = parser.parse_args(argv)
    if not 2 <= args.size <= 1000 or args.seed < 0:
        parser.error("size must be 2..1000, seed must be nonnegative")
    if not math.isfinite(args.budget_seconds) or args.budget_seconds <= 0:
        parser.error("budget-seconds must be finite and positive")
    if args.max_iterations < 1:
        parser.error("max-iterations must be positive")

    started = time.perf_counter()
    # Separate Numba/HiGHS warm-up from the wall-clock solve measurement.
    # Warm-up compilation and imports are still part of worker peak RSS.
    warm_start = time.perf_counter()
    warmup_solver()
    warmup_seconds = time.perf_counter() - warm_start
    case = make_case(args.size, args.seed, args.profile)
    metrics = run_case(
        case, budget_seconds=args.budget_seconds,
        max_iterations=args.max_iterations,
    )
    payload = {
        "schema_version": 1,
        "case": {
            "profile": args.profile, "customers": args.size,
            "seed": args.seed,
        },
        "metrics": asdict(metrics),
        "warmup_wall_seconds": warmup_seconds,
        "worker_total_wall_seconds": time.perf_counter() - started,
        # Peak RSS for the *whole fresh process*, not only the solver step.
        "worker_peak_rss_mib_including_warmup": process_peak_rss_mib(),
    }
    args.result_file.parent.mkdir(parents=True, exist_ok=True)
    args.result_file.write_text(
        json.dumps(payload, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
