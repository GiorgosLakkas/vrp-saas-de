"""Sprint 10E MIP repair stage accounting (no brittle runtime thresholds)."""
from __future__ import annotations

import math

import numpy as np
import pytest

from app.solver.mip_repair import (
    MipRepairConfig, mip_repair, restore_capacity_feasibility,
)
from app.solver.state import SolverState


def overloaded_state():
    dist = np.array([
        [0., 100., 150., 220.],
        [120., 0., 80., 100.],
        [160., 90., 0., 110.],
        [230., 110., 140., 0.],
    ])
    return SolverState(
        dist, dist,
        np.array([0., 6., 6., 1.]),
        np.zeros(4), vehicle_capacity=10., max_shift_duration=1e9,
        routes=[[0, 1, 2, 0], [0, 3, 0]],
    )


FIELDS = (
    "precompute_seconds", "model_seconds",
    "highs_setup_seconds", "warm_start_seconds",
    "solve_seconds", "postprocess_seconds",
)


@pytest.mark.parametrize("rounds", [1, 3])
def test_infeasible_repair_has_real_stage_timings(rounds):
    state = overloaded_state()
    outcome = restore_capacity_feasibility(
        state,
        MipRepairConfig(time_limit_seconds=.2, max_rounds=rounds),
        time_budget_seconds=2.,
    )
    assert outcome.rounds >= 1
    for field in FIELDS:
        value = getattr(outcome, field)
        assert math.isfinite(value)
        assert value >= 0.
    # The total duration includes evaluation and round orchestration.
    assert sum(getattr(outcome, name) for name in FIELDS) <= outcome.total_seconds + .02
    assert outcome.total_seconds > 0.


def test_already_feasible_repair_has_zero_heavy_stage_timings():
    state = overloaded_state()
    state.routes = [[0, 1, 0], [0, 2, 3, 0]]
    state.evaluate()
    result = mip_repair(state, MipRepairConfig(time_limit_seconds=.1))
    assert result.status == "already_feasible"
    assert all(getattr(result, name) == 0. for name in FIELDS)
