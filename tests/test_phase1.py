"""
Tests for app/solver/state.py and app/solver/local_search.py, using a
50-node asymmetric synthetic matrix as specified.

Covers:
- Objective formula correctness (distance + capacity-excess penalty +
  time-window-violation penalty).
- Initial-solution construction (Clarke-Wright savings, nearest-neighbor)
  visits every customer exactly once.
- Promises-matrix semantics: a reformed edge is tabu unless the candidate
  cost strictly beats the recorded threshold.
- End-to-end: the promises matrix, as actually consulted by the local
  search operators, is never violated by an accepted move (no cycling
  back below a previously abandoned cost threshold).
- A new global-best feasible solution wipes the promises matrix.
- Stagnation + trajectory-slope trigger the feasible -> infeasible phase
  transition (and suppress it while the trajectory is still improving
  fast), and the infeasible phase relaxes capacity via gamma and reverts
  after its allotted duration.
"""

from __future__ import annotations

import math
import random

import numpy as np
import pytest

from app.solver.local_search import (
    Phase1Config,
    Phase1Oscillator,
    is_tabu,
    local_search_step,
    new_promises_matrix,
    record_broken_edges,
)
from app.solver.state import SolverState

N = 50


# --------------------------------------------------------------------------
# Fixtures / synthetic data
# --------------------------------------------------------------------------


def make_synthetic_matrices(n: int = N, seed: int = 7) -> tuple[np.ndarray, np.ndarray]:
    """An (n+1) x (n+1) asymmetric distance/duration matrix pair (depot=0)."""
    rng = np.random.default_rng(seed)
    size = n + 1
    distance = rng.uniform(50.0, 900.0, size=(size, size))
    duration = rng.uniform(30.0, 700.0, size=(size, size))
    np.fill_diagonal(distance, 0.0)
    np.fill_diagonal(duration, 0.0)
    return distance, duration


def make_commercial_params(n: int = N, seed: int = 7):
    rng = np.random.default_rng(seed)
    demands = np.zeros(n + 1)
    demands[1:] = rng.integers(1, 10, size=n)
    service_times = np.zeros(n + 1)
    service_times[1:] = rng.uniform(60.0, 300.0, size=n)
    capacity = 30.0
    max_shift_duration = 1.0e9  # effectively unbounded: isolate capacity as
    # the only feasibility driver for these tests.
    return demands, service_times, capacity, max_shift_duration


def build_state(
    n: int = N, seed: int = 7, method: str = "nearest_neighbor", penalty_weight: float = 50.0
) -> SolverState:
    distance, duration = make_synthetic_matrices(n, seed)
    demands, service_times, capacity, max_shift = make_commercial_params(n, seed)
    state = SolverState(
        distance,
        duration,
        demands,
        service_times,
        capacity,
        max_shift,
        penalty_weight=penalty_weight,
        tw_penalty_weight=20.0,
    )
    state.build_initial_solution(method=method)
    return state


# --------------------------------------------------------------------------
# Sanity: asymmetric matrix fixture is actually asymmetric
# --------------------------------------------------------------------------


def test_synthetic_matrix_is_asymmetric():
    distance, duration = make_synthetic_matrices()
    assert distance.shape == (N + 1, N + 1)
    assert not np.allclose(distance, distance.T)
    assert not np.allclose(duration, duration.T)
    assert np.all(np.diag(distance) == 0.0)


# --------------------------------------------------------------------------
# state.py: objective formula
# --------------------------------------------------------------------------


def test_objective_formula_matches_manual_computation():
    distance = np.array(
        [
            [0.0, 10.0, 20.0],
            [10.0, 0.0, 5.0],
            [20.0, 5.0, 0.0],
        ]
    )
    duration = np.array(
        [
            [0.0, 100.0, 200.0],
            [100.0, 0.0, 50.0],
            [200.0, 50.0, 0.0],
        ]
    )
    demands = np.array([0.0, 8.0, 8.0])
    service_times = np.array([0.0, 30.0, 30.0])
    capacity = 10.0  # total demand 16 -> excess 6
    max_shift = 1.0e6
    earliest = np.array([0.0, 0.0, 0.0])
    latest = np.array([1.0e6, 50.0, 1.0e6])  # arrival at customer 1 is 100 > 50

    state = SolverState(
        distance,
        duration,
        demands,
        service_times,
        capacity,
        max_shift,
        earliest_arrival=earliest,
        latest_arrival=latest,
        penalty_weight=10.0,
        tw_penalty_weight=5.0,
        routes=[[0, 1, 2, 0]],
    )
    cost = state.evaluate()

    expected_distance = 10.0 + 5.0 + 20.0
    expected_excess = 6.0
    expected_tw_violation = 50.0  # arrival 100 - latest 50
    expected_cost = expected_distance + 10.0 * expected_excess + 5.0 * expected_tw_violation

    assert state.routing_distance_cost == pytest.approx(expected_distance)
    assert state.total_capacity_excess == pytest.approx(expected_excess)
    assert state.total_time_window_violation == pytest.approx(expected_tw_violation)
    assert cost == pytest.approx(expected_cost)
    assert state.is_feasible() is False


def test_objective_feasible_case_has_zero_penalties():
    distance, duration = make_synthetic_matrices(n=4, seed=1)
    demands = np.array([0.0, 1.0, 1.0, 1.0, 1.0])
    service_times = np.zeros(5)
    state = SolverState(
        distance,
        duration,
        demands,
        service_times,
        vehicle_capacity=10.0,
        max_shift_duration=1.0e9,
        routes=[[0, 1, 2, 3, 4, 0]],
    )
    state.evaluate()
    assert state.total_capacity_excess == 0.0
    assert state.total_time_window_violation == 0.0
    assert state.is_feasible() is True
    assert state.total_cost == pytest.approx(state.routing_distance_cost)


# --------------------------------------------------------------------------
# state.py: initial solution construction
# --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["nearest_neighbor", "savings"])
def test_initial_solution_visits_every_customer_exactly_once(method):
    state = build_state(method=method)
    visited: list[int] = []
    for route in state.routes:
        assert route[0] == 0
        assert route[-1] == 0
        visited.extend(route[1:-1])

    assert sorted(visited) == list(range(1, N + 1))
    assert math.isfinite(state.total_cost)


@pytest.mark.parametrize("method", ["nearest_neighbor", "savings"])
def test_initial_solution_respects_capacity(method):
    state = build_state(method=method)
    for route in state.routes:
        load = state.route_load(route)
        assert load <= state.vehicle_capacity + 1e-9


# --------------------------------------------------------------------------
# local_search.py: promises matrix semantics (unit-level)
# --------------------------------------------------------------------------


def test_is_tabu_requires_strict_improvement_over_threshold():
    promises = new_promises_matrix(5)
    record_broken_edges(promises, [(1, 2)], cost_before_move=1000.0)

    assert is_tabu(promises, [(1, 2)], candidate_cost=1000.0) is True  # equal: not strictly better
    assert is_tabu(promises, [(1, 2)], candidate_cost=1000.001) is True  # worse
    assert is_tabu(promises, [(1, 2)], candidate_cost=1500.0) is True  # much worse
    assert is_tabu(promises, [(1, 2)], candidate_cost=999.999) is False  # strictly better: allowed
    assert is_tabu(promises, [(1, 2)], candidate_cost=900.0) is False  # strictly better: allowed
    assert is_tabu(promises, [(3, 4)], candidate_cost=5000.0) is False  # untouched edge: never tabu


def test_record_broken_edges_overwrites_with_latest_threshold():
    promises = new_promises_matrix(5)
    record_broken_edges(promises, [(1, 2)], cost_before_move=1000.0)
    record_broken_edges(promises, [(1, 2)], cost_before_move=700.0)
    # The most recent abandonment cost (700) is now the bar to beat.
    assert is_tabu(promises, [(1, 2)], candidate_cost=800.0) is True
    assert is_tabu(promises, [(1, 2)], candidate_cost=650.0) is False


# --------------------------------------------------------------------------
# local_search.py: promises matrix prevents cycling, end-to-end
# --------------------------------------------------------------------------


def test_promises_matrix_never_violated_by_accepted_moves():
    """Run real local search steps on the 50-node instance and verify that
    every accepted move's formed edges respect whatever threshold the
    promises matrix held for them at acceptance time (i.e. the tabu rule
    was genuinely enforced, not just nominally present)."""
    state = build_state(seed=3, method="nearest_neighbor")
    promises = new_promises_matrix(state.n)
    rng = random.Random(123)

    applied_moves = 0
    checked_against_finite_threshold = 0

    for _ in range(400):
        current_cost = state.total_cost
        result = local_search_step(state, promises, rng, current_cost)
        if result is None:
            continue
        applied_moves += 1

        # The matrix here is exactly what local_search_step consulted
        # internally (we haven't recorded this iteration's broken edges
        # yet), so this re-checks the invariant it was supposed to uphold.
        for u, v in result.formed_edges:
            threshold = promises[u, v]
            if threshold != math.inf:
                checked_against_finite_threshold += 1
                assert result.cost < threshold - 1e-9, (
                    f"move reformed edge ({u},{v}) at cost {result.cost} "
                    f"without strictly beating promise threshold {threshold}"
                )

        record_broken_edges(promises, result.broken_edges, current_cost)
        state.routes = result.routes
        state.evaluate()

    assert applied_moves > 0
    # The matrix should have accumulated genuine finite thresholds over
    # 400 iterations (otherwise this test exercises nothing).
    assert np.isfinite(promises).sum() > 0


def test_promises_matrix_directly_blocks_a_crafted_reversal():
    """Construct a minimal, fully controlled scenario: break an edge,
    record its threshold, then confirm a hand-built candidate that
    reforms it below the threshold is rejected, and one that beats the
    threshold is accepted."""
    promises = new_promises_matrix(5)

    # Simulate: edge (2, 4) was broken while the solution cost was 500.0.
    record_broken_edges(promises, [(2, 4)], cost_before_move=500.0)

    # A later move reforms (2, 4) but only reaches cost 520 -- worse than
    # (does not beat) the 500 threshold recorded for this edge -- so it
    # must be tabu, even though it might look locally tempting.
    assert is_tabu(promises, formed_edges=[(2, 4)], candidate_cost=520.0) is True

    # A move that reforms (2, 4) and achieves a cost that genuinely beats
    # the historical abandonment cost is allowed.
    assert is_tabu(promises, formed_edges=[(2, 4)], candidate_cost=450.0) is False


# --------------------------------------------------------------------------
# local_search.py: new global best resets the promises matrix
# --------------------------------------------------------------------------


def test_new_global_best_feasible_resets_promises_matrix():
    # Penalty must dominate the distance scale of this random non-metric matrix
    # (one move can save ~800 m); with a weak penalty the steepest-descent scan
    # rationally trades capacity excess for distance and never finds a
    # feasible improvement, so the reset path would not be exercised.
    state = build_state(seed=11, method="nearest_neighbor", penalty_weight=5_000.0)
    # Large stagnation threshold: keep the oscillator in the feasible
    # phase (gamma == 1.0) for the whole run so only the "new best" reset
    # path is exercised.
    config = Phase1Config(stagnation_threshold=10_000, seed=5)
    osc = Phase1Oscillator(state, config)

    reset_events = 0
    for _ in range(300):
        prev_best = osc.best_cost
        osc.step()
        if osc.best_cost < prev_best - 1e-9:
            reset_events += 1
            assert np.isinf(osc.promises_matrix).all()

    assert osc.phase == "feasible"
    assert reset_events > 0


# --------------------------------------------------------------------------
# local_search.py: slope mechanism (isolated unit test)
# --------------------------------------------------------------------------


def test_slope_suppresses_transition_while_still_improving():
    state = build_state(n=2, seed=1)
    config = Phase1Config(stagnation_threshold=5, slope_window=10, slope_threshold=0.5, seed=0)
    osc = Phase1Oscillator(state, config)

    osc.iterations_since_improvement = 10  # already past stagnation_threshold

    # Strongly improving trajectory (slope much steeper than -0.5).
    osc.cost_history = [100.0 - 10.0 * i for i in range(10)]
    assert osc.trajectory_slope() < -0.5
    assert osc.should_transition_to_infeasible() is False

    # Flat / stagnant trajectory.
    osc.cost_history = [100.0 for _ in range(10)]
    assert osc.trajectory_slope() == pytest.approx(0.0)
    assert osc.should_transition_to_infeasible() is True


def test_transition_suppressed_below_stagnation_threshold():
    state = build_state(n=2, seed=1)
    config = Phase1Config(stagnation_threshold=50, seed=0)
    osc = Phase1Oscillator(state, config)
    osc.iterations_since_improvement = 10  # below threshold
    osc.cost_history = [100.0 for _ in range(10)]
    assert osc.should_transition_to_infeasible() is False


# --------------------------------------------------------------------------
# local_search.py: full feasible <-> infeasible oscillation
# --------------------------------------------------------------------------


def test_stagnation_triggers_infeasible_phase_and_gamma_relaxation():
    """A single-customer instance has no possible relocation/swap/2-opt
    move (there's nothing to relocate/swap/reverse against), so local
    search can never improve it: iterations_since_improvement grows every
    step, deterministically forcing the stagnation trigger."""
    distance = np.array([[0.0, 100.0], [100.0, 0.0]])
    duration = np.array([[0.0, 500.0], [500.0, 0.0]])
    demands = np.array([0.0, 5.0])
    service_times = np.array([0.0, 60.0])
    state = SolverState(
        distance,
        duration,
        demands,
        service_times,
        vehicle_capacity=10.0,
        max_shift_duration=1.0e9,
    )
    state.build_initial_solution(method="nearest_neighbor")
    assert state.is_feasible() is True

    config = Phase1Config(
        stagnation_threshold=5,
        slope_window=5,
        slope_threshold=1e-9,
        iters_in_infeasible_per_customer=4.0,
        gamma_deep_probability=1.0,
        gamma_deep=1.25,
        seed=1,
    )
    osc = Phase1Oscillator(state, config)
    assert osc.phase == "feasible"
    assert state.capacity_relaxation_gamma == 1.0

    for _ in range(5):
        osc.step()

    assert osc.phase == "infeasible"
    assert state.capacity_relaxation_gamma == pytest.approx(config.gamma_deep)
    assert osc.transition_count == 1

    expected_infeasible_iters = round(config.iters_in_infeasible_per_customer * state.n)
    for _ in range(expected_infeasible_iters):
        osc.step()

    assert osc.phase == "feasible"
    assert state.capacity_relaxation_gamma == 1.0


def test_oscillator_run_returns_a_state():
    state = build_state(n=30, seed=42)
    config = Phase1Config(stagnation_threshold=30, slope_window=10, slope_threshold=1e-3, seed=9)
    osc = Phase1Oscillator(state, config)
    result_state = osc.run(150)
    assert isinstance(result_state, SolverState)
    assert math.isfinite(result_state.total_cost)
    # Every customer must still be present exactly once.
    visited: list[int] = []
    for route in result_state.routes:
        visited.extend(route[1:-1])
    assert sorted(visited) == list(range(1, 31))


# --------------------------------------------------------------------------
# Regression: feasibility must be judged against TRUE capacity, never the
# gamma-relaxed limit used only to shape the penalized objective.
# --------------------------------------------------------------------------


def _overloaded_single_route_state() -> SolverState:
    d = np.array([[0.0, 10.0, 10.0], [10.0, 0.0, 5.0], [10.0, 5.0, 0.0]])
    return SolverState(
        d,
        d,
        np.array([0.0, 60.0, 50.0]),  # load 110 on a single route
        np.zeros(3),
        vehicle_capacity=100.0,
        max_shift_duration=1.0e9,
        routes=[[0, 1, 2, 0]],
    )


def test_is_feasible_ignores_gamma_relaxation():
    state = _overloaded_single_route_state()
    assert state.is_feasible() is False  # 110 > 100

    state.capacity_relaxation_gamma = 1.25  # what the infeasible phase sets
    state.evaluate()
    # The *penalized* objective sees no excess under relaxation...
    assert state.total_capacity_excess == 0.0
    # ...but the solution is still truly infeasible.
    assert state.true_capacity_excess() == pytest.approx(10.0)
    assert state.is_feasible() is False


def test_oscillator_never_records_relaxed_capacity_state_as_best():
    """During the infeasible phase a relaxed-capacity state can look cheap
    and 'feasible'. It must never be adopted as the best feasible solution."""
    state = _overloaded_single_route_state()
    state.capacity_relaxation_gamma = 1.25
    state.evaluate()

    osc = Phase1Oscillator(state, Phase1Config(seed=0))
    osc.phase = "infeasible"
    osc.infeasible_iters_remaining = 50  # stay in the infeasible phase
    assert osc.best_state is None

    for _ in range(5):
        osc.step()  # one route only: load can never drop below 110

    assert osc.best_state is None
    assert osc.best_cost == math.inf
