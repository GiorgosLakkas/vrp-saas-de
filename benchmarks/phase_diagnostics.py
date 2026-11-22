"""Summarize *measured* Sprint 10C RoutePilot phase timings.

Usage:
  python -m benchmarks.phase_diagnostics \
    --input reference-results/cvrp-smoke.json \
    --output reference-results/phase-diagnostics.json

No synthetic timing data is created here. The input is an actual benchmark
JSON file produced by benchmarks.compare. Measurements are not disjoint:
phase1_step_seconds is a subset of phase1_seconds, and repair_seconds can be
part of Phase 1 or finalization. Do not sum overlapping measurements.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path


SCALAR_TIMINGS = (
    "construction_seconds", "initial_repair_seconds",
    "oscillator_setup_seconds", "phase1_seconds",
    "phase1_step_seconds", "longest_phase1_step_seconds",
    "finalization_seconds", "repair_seconds", "budget_overrun_seconds",
    "repair_precompute_seconds", "repair_model_seconds",
    "repair_highs_setup_seconds", "repair_warm_start_seconds",
    "repair_solver_seconds", "repair_postprocess_seconds",
)


def analyze(comparison: dict) -> dict:
    if comparison.get("schema_version") != 1 or not isinstance(comparison.get("results"), list):
        raise ValueError("Expected a Sprint 10C comparison report")
    observations = comparison["results"]
    profiles: list[dict] = []
    for row in observations:
        if row.get("solver") != "routepilot":
            continue
        measurement = row.get("engine_profile")
        if not isinstance(measurement, dict):
            raise ValueError("RoutePilot comparison row lacks measured engine profile")
        for field in SCALAR_TIMINGS:
            val = measurement.get(field)
            if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(val) or val < 0:
                raise ValueError(f"Invalid measured {field}")
        for field in ("iterations", "phase1_steps_crossing_deadline", "repair_calls"):
            val = measurement.get(field)
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                raise ValueError(f"Invalid measured {field}")
        if not isinstance(measurement.get("construction_exceeded_loop_deadline"), bool):
            raise ValueError("Invalid deadline diagnostic")
        measured_elapsed = row.get("solve_seconds")
        if not isinstance(measured_elapsed, (float, int)) or not math.isfinite(measured_elapsed) or measured_elapsed < 0:
            raise ValueError("Invalid solve elapsed seconds")
        profiles.append({
            "customers": row["customers"],
            "seed": row["seed"],
            "status": row["status"],
            "budget_compliant": row["budget_compliant"],
            "solve_seconds": measured_elapsed,
            "warmup_seconds": row.get("warmup_seconds"),
            **{key: measurement[key] for key in SCALAR_TIMINGS},
            "iterations": measurement["iterations"],
            "phase1_steps_crossing_deadline": measurement["phase1_steps_crossing_deadline"],
            "construction_exceeded_loop_deadline": measurement["construction_exceeded_loop_deadline"],
            "repair_calls": measurement["repair_calls"],
            "stopped_by": measurement["stopped_by"],
        })
    if not profiles:
        raise ValueError("No RoutePilot phase measurements found")
    aggregate = []
    sizes = sorted({r["customers"] for r in profiles})
    for size in sizes:
        items = [row for row in profiles if row["customers"] == size]
        aggregate.append({
            "customers": size,
            "attempts": len(items),
            "budget_overruns": sum(row["budget_compliant"] is False for row in items),
            "construction_exceeded_loop_deadline": sum(
                row["construction_exceeded_loop_deadline"] for row in items
            ),
            "phase1_steps_crossing_deadline": sum(
                row["phase1_steps_crossing_deadline"] for row in items
            ),
            "median_solve_seconds": statistics.median(row["solve_seconds"] for row in items),
            **{
                f"median_{field}": statistics.median(row[field] for row in items)
                for field in SCALAR_TIMINGS
            },
        })
    return {
        "schema_version": 1,
        "source_revision": comparison.get("metadata", {}).get("revision"),
        "note": ("Observational phase timings, overlapping subcategories, "
                 "Numba scan cannot currently be preempted in-flight"),
        "profiles": profiles,
        "summary": aggregate,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    data = json.loads(args.input.read_text(encoding="utf-8"))
    out = analyze(data)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(out, allow_nan=False, indent=2) + "\n", encoding="utf-8")
    for row in out["summary"]:
        print(f"n={row['customers']} budget_overruns={row['budget_overruns']}/"
              f"{row['attempts']} construction={row['median_construction_seconds']:.4f}s "
              f"phase1={row['median_phase1_seconds']:.4f}s "
              f"steps_total={row['median_phase1_step_seconds']:.4f}s "
              f"longest_step={row['median_longest_phase1_step_seconds']:.4f}s "
              f"repairs={row['median_repair_seconds']:.4f}s "
              f"(pre={row['median_repair_precompute_seconds']:.4f}s "
              f"model={row['median_repair_model_seconds']:.4f}s "
              f"setup={row['median_repair_highs_setup_seconds']:.4f}s "
              f"warm={row['median_repair_warm_start_seconds']:.4f}s "
              f"HiGHS={row['median_repair_solver_seconds']:.4f}s "
              f"post={row['median_repair_postprocess_seconds']:.4f}s) "
              f"finalize={row['median_finalization_seconds']:.4f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
