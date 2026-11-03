"""
Local search for the VRP solver (Phase 1).

Owns:
- The promises matrix (cost-based tabu memory over directed edges).
- Local search operators: relocation, swap, and 2-opt, with delta-cost
  evaluation accelerated by the numba-jitted route kernels in
  app/solver/state.py.
- Phase 1 infeasible-space oscillation: a feasible <-> infeasible phase
  controller that relaxes vehicle capacity (gamma) to escape local optima,
  driven by a stagnation counter and a trajectory-slope check.

Rules (see CLAUDE.md):
- No Euclidean/haversine distance -- read strictly from
  `distance_matrix[i, j]` / `duration_matrix[i, j]` via the SolverState
  helpers in app/solver/state.py.
- Hot loops reuse the numba `@njit` kernels from state.py rather than
  re-implementing plain-Python distance/duration summation.
- This module must not call into app/solver/mip_repair.py directly;
  orchestration between phases lives in app/solver/engine.py.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

import numpy as np

from app.solver.state import SolverState

Edge = tuple[int, int]
Route = list[int]

_EPS = 1e-9


# --------------------------------------------------------------------------
# Promises matrix (cost-based tabu memory)
# --------------------------------------------------------------------------


def new_promises_matrix(n_nodes: int) -> np.ndarray:
    """An (n_nodes+1) x (n_nodes+1) matrix of cost thresholds, all +inf."""
    size = n_nodes + 1
    return np.full((size, size), np.inf, dtype=np.float64)


def reset_promises_matrix(promises_matrix: np.ndarray) -> None:
    promises_matrix.fill(np.inf)


def record_broken_edges(
    promises_matrix: np.ndarray, broken_edges: Iterable[Edge], cost_before_move: float
) -> None:
    """Record the cost that existed when each edge in `broken_edges` was
    broken, as a threshold future reformations of that edge must beat."""
    for u, v in broken_edges:
        promises_matrix[u, v] = cost_before_move


def is_tabu(promises_matrix: np.ndarray, formed_edges: Iterable[Edge], candidate_cost: float) -> bool:
    """A move is tabu if it reforms an edge whose recorded promise cost is
    not strictly beaten by `candidate_cost`."""
    for u, v in formed_edges:
        threshold = promises_matrix[u, v]
        if threshold != math.inf and candidate_cost >= threshold - _EPS:
            return True
    return False


# --------------------------------------------------------------------------
# Promises matrix (candidate neighbor list), used to restrict the moves
# the operators below consider to each customer's nearest neighbors. This
# keeps neighborhood exploration tractable as N grows.
# --------------------------------------------------------------------------


def build_candidate_neighbors(distance_matrix: np.ndarray, k_neighbors: int) -> np.ndarray:
    """For each node, the indices of its `k_neighbors` nearest nodes by
    directed distance (outgoing edge cost), excluding itself."""
    n = distance_matrix.shape[0]
    k = min(k_neighbors, n - 1)
    neighbors = np.zeros((n, k), dtype=np.int64)
    for i in range(n):
        order = np.argsort(distance_matrix[i])
        order = order[order != i][:k]
        neighbors[i, : len(order)] = order
    return neighbors


# --------------------------------------------------------------------------
# Shared helpers for operators
# --------------------------------------------------------------------------


def _edges_of(route: Route) -> set[Edge]:
    return set(zip(route[:-1], route[1:]))


def _changed_edges(old_routes: list[Route], new_routes: list[Route]) -> tuple[set[Edge], set[Edge]]:
    old_edges: set[Edge] = set()
    new_edges: set[Edge] = set()
    for r in old_routes:
        old_edges |= _edges_of(r)
    for r in new_routes:
        new_edges |= _edges_of(r)
    broken = old_edges - new_edges
    formed = new_edges - old_edges
    return broken, formed


class _Clock:
    """Polls a wall-clock deadline every 64 candidate evaluations so a long
    neighborhood scan can abort promptly (a full scan costs ~0.2 s at N=60
    and ~1.8 s at N=200). `deadline` is an absolute time.perf_counter()
    value; None disables the check."""

    __slots__ = ("deadline", "count")

    def __init__(self, deadline: Optional[float]) -> None:
        self.deadline = deadline
        self.count = 0

    def expired(self) -> bool:
        if self.deadline is None:
            return False
        self.count += 1
        return (self.count & 63) == 0 and time.perf_counter() > self.deadline


@dataclass
class MoveResult:
    routes: list[Route]
    cost: float
    broken_edges: set[Edge]
    formed_edges: set[Edge]


# --------------------------------------------------------------------------
# Operator 1: Relocation (single customer moved to a new position, same
# route or a different route).
# --------------------------------------------------------------------------


def try_relocation_moves(
    state: SolverState,
    promises_matrix: np.ndarray,
    rng: random.Random,
    current_cost: float,
    deadline: Optional[float] = None,
) -> Optional[MoveResult]:
    clock = _Clock(deadline)
    routes = state.routes
    num_routes = len(routes)

    route_order = list(range(num_routes))
    rng.shuffle(route_order)

    for r_from in route_order:
        route_from = routes[r_from]
        positions_from = list(range(1, len(route_from) - 1))
        rng.shuffle(positions_from)

        for pos_from in positions_from:
            customer = route_from[pos_from]
            new_route_from = route_from[:pos_from] + route_from[pos_from + 1 :]

            target_order = list(range(num_routes))
            rng.shuffle(target_order)

            for r_to in target_order:
                base_route_to = routes[r_to] if r_to != r_from else new_route_from
                insertion_positions = list(range(0, len(base_route_to) - 1))
                rng.shuffle(insertion_positions)

                for pos_to in insertion_positions:
                    if clock.expired():
                        return None
                    if r_to == r_from and pos_to == pos_from - 1:
                        continue  # no-op: reinserted exactly where it was

                    new_route_to = (
                        base_route_to[: pos_to + 1] + [customer] + base_route_to[pos_to + 1 :]
                    )

                    if r_to == r_from:
                        old_region = [route_from]
                        new_region = [new_route_to]
                        changed = {r_from: new_route_to}
                    else:
                        old_region = [route_from, routes[r_to]]
                        new_region = [new_route_from, new_route_to]
                        changed = {r_from: new_route_from, r_to: new_route_to}

                    broken, formed = _changed_edges(old_region, new_region)
                    old_cost = sum(state.penalized_route_cost(r) for r in old_region)
                    new_cost = sum(state.penalized_route_cost(r) for r in new_region)
                    candidate_cost = current_cost + (new_cost - old_cost)

                    if candidate_cost >= current_cost - _EPS:
                        continue
                    if is_tabu(promises_matrix, formed, candidate_cost):
                        continue

                    new_routes = routes[:]
                    for idx, r in changed.items():
                        new_routes[idx] = r
                    new_routes = [r for r in new_routes if len(r) > 2]
                    return MoveResult(new_routes, candidate_cost, broken, formed)

    return None


# --------------------------------------------------------------------------
# Operator 2: Swap (exchange the positions of two customers, same route or
# different routes).
# --------------------------------------------------------------------------


def try_swap_moves(
    state: SolverState,
    promises_matrix: np.ndarray,
    rng: random.Random,
    current_cost: float,
    deadline: Optional[float] = None,
) -> Optional[MoveResult]:
    clock = _Clock(deadline)
    routes = state.routes
    positions: list[tuple[int, int]] = [
        (r, pos) for r, route in enumerate(routes) for pos in range(1, len(route) - 1)
    ]
    rng.shuffle(positions)

    for i in range(len(positions)):
        r1, p1 = positions[i]
        rest = positions[i + 1 :]
        rng.shuffle(rest)

        for r2, p2 in rest:
            if clock.expired():
                return None
            if r1 == r2 and p1 == p2:
                continue

            route1 = routes[r1]
            route2 = routes[r2]
            c1 = route1[p1]
            c2 = route2[p2]

            if r1 == r2:
                new_route = route1[:]
                new_route[p1], new_route[p2] = new_route[p2], new_route[p1]
                old_region = [route1]
                new_region = [new_route]
                changed = {r1: new_route}
            else:
                new_route1 = route1[:]
                new_route2 = route2[:]
                new_route1[p1] = c2
                new_route2[p2] = c1
                old_region = [route1, route2]
                new_region = [new_route1, new_route2]
                changed = {r1: new_route1, r2: new_route2}

            broken, formed = _changed_edges(old_region, new_region)
            old_cost = sum(state.penalized_route_cost(r) for r in old_region)
            new_cost = sum(state.penalized_route_cost(r) for r in new_region)
            candidate_cost = current_cost + (new_cost - old_cost)

            if candidate_cost >= current_cost - _EPS:
                continue
            if is_tabu(promises_matrix, formed, candidate_cost):
                continue

            new_routes = routes[:]
            for idx, r in changed.items():
                new_routes[idx] = r
            return MoveResult(new_routes, candidate_cost, broken, formed)

    return None


# --------------------------------------------------------------------------
# Operator 3: 2-opt (reverse a segment within a single route). Asymmetric
# matrices mean the reversed segment's internal edges genuinely change
# cost (not just the two boundary edges), so the candidate route is
# re-evaluated via the numba route kernels rather than an O(1) shortcut.
# --------------------------------------------------------------------------


def try_2opt_moves(
    state: SolverState,
    promises_matrix: np.ndarray,
    rng: random.Random,
    current_cost: float,
    deadline: Optional[float] = None,
) -> Optional[MoveResult]:
    clock = _Clock(deadline)
    routes = state.routes
    route_order = list(range(len(routes)))
    rng.shuffle(route_order)

    for r in route_order:
        route = routes[r]
        length = len(route)
        if length < 5:  # need >= 2 customers between the two broken edges
            continue

        candidates = [
            (a, b)
            for a in range(0, length - 1)
            for b in range(a + 2, length - 1)
        ]
        rng.shuffle(candidates)

        for a, b in candidates:
            if clock.expired():
                return None
            new_route = route[: a + 1] + route[a + 1 : b + 1][::-1] + route[b + 1 :]

            broken, formed = _changed_edges([route], [new_route])
            old_cost = state.penalized_route_cost(route)
            new_cost = state.penalized_route_cost(new_route)
            candidate_cost = current_cost + (new_cost - old_cost)

            if candidate_cost >= current_cost - _EPS:
                continue
            if is_tabu(promises_matrix, formed, candidate_cost):
                continue

            new_routes = routes[:]
            new_routes[r] = new_route
            return MoveResult(new_routes, candidate_cost, broken, formed)

    return None


_OPERATORS = (try_relocation_moves, try_swap_moves, try_2opt_moves)


def local_search_step(
    state: SolverState,
    promises_matrix: np.ndarray,
    rng: random.Random,
    current_cost: float,
    deadline: Optional[float] = None,
) -> Optional[MoveResult]:
    """Try the three operators, in randomized order, and return the first
    accepted (improving, non-tabu) move found. If `deadline` (absolute
    time.perf_counter()) passes mid-scan, returns None."""
    operators = list(_OPERATORS)
    rng.shuffle(operators)
    for operator in operators:
        result = operator(state, promises_matrix, rng, current_cost, deadline)
        if result is not None:
            return result
        if deadline is not None and time.perf_counter() > deadline:
            return None
    return None


# --------------------------------------------------------------------------
# Phase 1: feasible / infeasible oscillation with stagnation + slope
# triggers, and gamma capacity relaxation.
# --------------------------------------------------------------------------


@dataclass
class Phase1Config:
    stagnation_threshold: int = 300
    """Iterations without a new best solution before considering a
    transition into infeasible space."""

    slope_window: int = 50
    """Lookback window (iterations) for the trajectory slope check."""

    slope_threshold: float = 1e-3
    """Minimum (magnitude of) improvement slope. If the recent trajectory
    is still improving at least this fast, the transition to infeasible
    space is suppressed even past `stagnation_threshold`."""

    gamma_gentle_range: tuple[float, float] = (1.02, 1.08)
    """Range for a gentle capacity relaxation (light diversification)."""

    gamma_deep: float = 1.25
    """Capacity relaxation for a deep local-optimum escape."""

    gamma_deep_probability: float = 0.7
    """Probability of sampling `gamma_deep` over the gentle range."""

    iters_in_infeasible_per_customer: float = 2.0
    """`iters_in_infeasible = round(this * N)` customers."""

    stagnation_threshold_shrink_factor: float = 1.0 / 3.0
    """After the first feasible->infeasible transition, the stagnation
    threshold is shrunk by this factor (the search now knows how to
    escape, so it need not wait as long before trying again)."""

    min_stagnation_threshold: int = 25

    seed: Optional[int] = None


class Phase1Oscillator:
    """Drives Phase 1 local search through feasible/infeasible oscillation.

    Call `.step()` repeatedly (or `.run(max_iterations)`), then read
    `.best_state` for the best feasible solution found.
    """

    def __init__(self, state: SolverState, config: Optional[Phase1Config] = None) -> None:
        self.state = state
        self.config = config or Phase1Config()
        self.rng = random.Random(self.config.seed)

        self.promises_matrix = new_promises_matrix(state.n)

        self.phase: str = "feasible"
        self.cost_history: list[float] = []
        self.iterations_since_improvement: int = 0
        self.infeasible_iters_remaining: int = 0
        self.transition_count: int = 0
        self.iteration: int = 0
        self.last_transition_iteration: Optional[int] = None

        self.current_stagnation_threshold = self.config.stagnation_threshold

        if not math.isfinite(state.total_cost):
            state.evaluate()

        self.best_state: Optional[SolverState] = state.copy() if state.is_feasible() else None
        self.best_cost: float = self.best_state.total_cost if self.best_state else math.inf

    # -- promises matrix -------------------------------------------------

    def reset_promises(self) -> None:
        reset_promises_matrix(self.promises_matrix)

    # -- slope / stagnation trigger --------------------------------------

    def _record_cost(self, cost: float) -> None:
        self.cost_history.append(cost)
        if len(self.cost_history) > self.config.slope_window:
            self.cost_history.pop(0)

    def trajectory_slope(self) -> float:
        """Least-squares slope of recent total_cost over iteration index.

        Negative = improving (cost decreasing). Returns 0.0 when there is
        not yet enough history to estimate a trend.
        """
        if len(self.cost_history) < 2:
            return 0.0
        xs = np.arange(len(self.cost_history), dtype=np.float64)
        ys = np.asarray(self.cost_history, dtype=np.float64)
        slope, _ = np.polyfit(xs, ys, 1)
        return float(slope)

    def should_transition_to_infeasible(self) -> bool:
        if self.phase != "feasible":
            return False
        if self.iterations_since_improvement < self.current_stagnation_threshold:
            return False
        slope = self.trajectory_slope()
        # Still improving faster than the threshold -> suppress transition.
        if slope <= -abs(self.config.slope_threshold):
            return False
        return True

    # -- gamma sampling ----------------------------------------------------

    def _sample_gamma(self) -> float:
        if self.rng.random() < self.config.gamma_deep_probability:
            return self.config.gamma_deep
        lo, hi = self.config.gamma_gentle_range
        return self.rng.uniform(lo, hi)

    # -- phase transitions -------------------------------------------------

    def transition_to_infeasible(self) -> None:
        self.phase = "infeasible"
        self.state.capacity_relaxation_gamma = self._sample_gamma()
        self.state.evaluate()
        self.infeasible_iters_remaining = max(
            1, round(self.config.iters_in_infeasible_per_customer * max(self.state.n, 1))
        )
        self.reset_promises()
        self.transition_count += 1
        self.last_transition_iteration = self.iteration
        if self.transition_count == 1:
            self.current_stagnation_threshold = max(
                self.config.min_stagnation_threshold,
                round(self.config.stagnation_threshold * self.config.stagnation_threshold_shrink_factor),
            )

    def transition_to_feasible(self) -> None:
        self.phase = "feasible"
        self.state.capacity_relaxation_gamma = 1.0
        self.state.evaluate()
        self.reset_promises()
        self.iterations_since_improvement = 0
        self.last_transition_iteration = self.iteration

    # -- external mutation (Phase 2 hand-off) ------------------------------

    def sync_after_external_change(self) -> bool:
        """Re-synchronise after another phase (MIP repair, orchestrated by
        app/solver/engine.py) mutated `self.state` in place.

        The edit is a discontinuity in the search trajectory, so: recompute
        the state, wipe the promises matrix (its thresholds refer to
        solutions that no longer exist), drop the slope history, and adopt
        the state as the new global best if it is truly feasible and
        better. Returns True if a new global best was recorded.
        """
        self.state.evaluate()
        self.reset_promises()
        self.cost_history.clear()
        if self.state.is_feasible() and self.state.total_cost < self.best_cost - _EPS:
            self.best_cost = self.state.total_cost
            self.best_state = self.state.copy()
            self.iterations_since_improvement = 0
            return True
        return False

    # -- main loop -----------------------------------------------------

    def step(self, deadline: Optional[float] = None) -> bool:
        """One local-search iteration. `deadline` is an optional absolute
        time.perf_counter() value after which the neighborhood scan aborts."""
        self.iteration += 1
        current_cost = self.state.total_cost

        result = local_search_step(
            self.state, self.promises_matrix, self.rng, current_cost, deadline
        )
        applied = result is not None

        if applied:
            record_broken_edges(self.promises_matrix, result.broken_edges, current_cost)
            self.state.routes = result.routes
            self.state.evaluate()

        current_cost = self.state.total_cost
        self._record_cost(current_cost)

        found_new_best = False
        if self.state.is_feasible() and current_cost < self.best_cost - _EPS:
            self.best_cost = current_cost
            self.best_state = self.state.copy()
            found_new_best = True

        if found_new_best:
            self.iterations_since_improvement = 0
            self.reset_promises()
        else:
            self.iterations_since_improvement += 1

        if self.phase == "feasible":
            if self.should_transition_to_infeasible():
                self.transition_to_infeasible()
        else:
            self.infeasible_iters_remaining -= 1
            if self.infeasible_iters_remaining <= 0:
                self.transition_to_feasible()

        return applied

    def run(self, max_iterations: int) -> SolverState:
        for _ in range(max_iterations):
            self.step()
        return self.best_state if self.best_state is not None else self.state


def run_local_search(
    state: SolverState,
    promises_matrix: Optional[np.ndarray] = None,
    allow_infeasible: bool = True,
    max_iterations: int = 500,
    config: Optional[Phase1Config] = None,
) -> SolverState:
    """Convenience entry point: run Phase 1 oscillating local search on
    `state` for `max_iterations` and return the best feasible solution
    found (or the final state if none was feasible).

    `promises_matrix` is accepted for API compatibility but Phase1Oscillator
    owns and manages its own matrix internally; pass one in only if you
    want to seed it with existing promises.
    """
    oscillator = Phase1Oscillator(state, config=config)
    if promises_matrix is not None:
        oscillator.promises_matrix = promises_matrix
    if not allow_infeasible:
        oscillator.current_stagnation_threshold = 10**9  # effectively never transition
    return oscillator.run(max_iterations)
