"""Sprint 10D: nonintrusive timings and budget overrun reporting.

The tests do NOT assert machine-specific throughput, and no production
optimization algorithm or Numba kernel is swapped out.
"""
from __future__ import annotations

import time

import numpy as np
import pytest

from app.solver.engine import EngineConfig, SolverEngine
from benchmarks.baselines import solve_routepilot
from benchmarks.fixtures import make_case
from benchmarks.phase_diagnostics import SCALAR_TIMINGS, analyze


def _engine(budget=0.05):
    matrix = np.array([[0., 100.], [120., 0.]], dtype=np.float64)
    return SolverEngine(
        matrix, matrix, np.array([0., 1.]),
        np.array([0., 0.]), 10., 1e9,
        route_capacities=[10.], route_shift_limits=[1e9],
        config=EngineConfig(time_budget_seconds=budget, max_iterations=2),
    )


def test_phase_stats_are_finite_nonnegative_and_reset_per_solve():
    engine = _engine()
    for _ in range(2):
        state = engine.solve()
        stats = engine.stats
        assert state.is_feasible()
        assert stats.feasible
        assert stats.elapsed_seconds >= 0
        assert stats.construction_seconds >= 0
        assert stats.oscillator_setup_seconds >= 0
        assert stats.phase1_step_seconds >= 0
        assert stats.longest_phase1_step_seconds >= 0
        assert stats.phase1_seconds >= stats.phase1_step_seconds - 1e-7
        assert stats.finalization_seconds >= 0
        assert stats.initial_repair_seconds >= 0
        assert stats.budget_overrun_seconds == pytest.approx(
            max(0., stats.elapsed_seconds - engine.config.time_budget_seconds)
        )
        assert stats.phase1_steps_crossing_deadline >= 0


def test_overrun_is_recorded_if_construction_crosses_deadline(monkeypatch):
    engine = _engine(budget=0.002)
    original = engine._build_state

    def slow_initialization():
        time.sleep(0.03)
        return original()

    monkeypatch.setattr(engine, "_build_state", slow_initialization)
    state = engine.solve()
    assert state.is_feasible()
    assert engine.stats.construction_seconds >= 0.02
    assert engine.stats.construction_exceeded_loop_deadline is True
    assert engine.stats.budget_overrun_seconds > 0
    assert engine.stats.iterations == 0


def test_benchmark_exposes_profile_without_reference_solver_dependency():
    case = make_case(6, 14, "capacity")
    result = solve_routepilot(case, .05)
    assert result.engine_profile is not None
    profile = result.engine_profile
    assert profile["iterations"] >= 0
    assert profile["construction_seconds"] >= 0
    assert profile["budget_overrun_seconds"] >= 0
    assert profile["repair_calls"] >= 0
    assert isinstance(profile["construction_exceeded_loop_deadline"], bool)


def test_diagnostics_preserve_budget_exceedance_and_phase_breakdown():
    record = {
        "solver": "routepilot", "customers": 12, "seed": 0,
        "status": "ok", "budget_compliant": False,
        "solve_seconds": 1.3, "warmup_seconds": 5.0,
        "engine_profile": {
            **{name: .1 for name in SCALAR_TIMINGS},
            "iterations": 2, "repair_calls": 1,
            "phase1_steps_crossing_deadline": 1,
            "construction_exceeded_loop_deadline": False,
            "stopped_by": "time_budget",
        },
    }
    result = analyze({
        "schema_version": 1, "metadata": {"revision": "abc123"},
        "results": [record, {"solver": "ortools", "customers": 12}],
    })
    assert result["source_revision"] == "abc123"
    assert result["summary"][0]["budget_overruns"] == 1
    assert result["summary"][0]["phase1_steps_crossing_deadline"] == 1
    assert result["profiles"][0]["longest_phase1_step_seconds"] == .1
    assert result["profiles"][0]["warmup_seconds"] == 5.0


def test_diagnostics_refuse_missing_phase_measurements():
    with pytest.raises(ValueError, match="lacks measured engine profile"):
        analyze({"schema_version": 1, "results": [
            {"solver": "routepilot", "customers": 12, "engine_profile": None}
        ]})
