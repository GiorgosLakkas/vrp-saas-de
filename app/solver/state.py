"""
Solution state for the VRP solver.

Owns:
- Route arrays (vehicle -> ordered list of node indices, depot = 0).
- Per-route load and duration trackers (capacity, duration = driving time
  + service_time).
- Time-window arrival propagation (earliest_arrival / latest_arrival).
- The objective evaluator.
- Greedy initial-solution construction (Clarke-Wright savings and
  nearest-neighbor).

Rules (see CLAUDE.md):
- No Euclidean/haversine distance. All cost reads come from
  `distance_matrix[i, j]` (meters) and `duration_matrix[i, j]` (seconds),
  pre-computed and passed in from app/services/osrm.py. Matrices may be
  asymmetric; never assume distance_matrix[i, j] == distance_matrix[j, i].
- Node 0 is always the depot; nodes 1..N are customers.
- Hot-path evaluation loops are JIT-compiled with numba (@njit).
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np
from numba import njit

DEPOT = 0


# --------------------------------------------------------------------------
# Numba-accelerated route-level kernels. These operate on a single route
# (a 1D array of node indices, starting and ending at the depot) and the
# pre-computed asymmetric matrices. They are the hot path shared by both
# full-state evaluation (here) and local-search delta evaluation
# (app/solver/local_search.py).
# --------------------------------------------------------------------------


@njit(cache=True)
def _route_distance_njit(route: np.ndarray, distance_matrix: np.ndarray) -> float:
    total = 0.0
    for idx in range(route.shape[0] - 1):
        total += distance_matrix[route[idx], route[idx + 1]]
    return total


@njit(cache=True)
def _route_load_njit(route: np.ndarray, demands: np.ndarray) -> float:
    total = 0.0
    for idx in range(1, route.shape[0] - 1):
        total += demands[route[idx]]
    return total


@njit(cache=True)
def _route_duration_and_tw_violation_njit(
    route: np.ndarray,
    duration_matrix: np.ndarray,
    service_times: np.ndarray,
    earliest_arrival: np.ndarray,
    latest_arrival: np.ndarray,
    has_time_windows: bool,
) -> tuple[float, float]:
    """Propagate arrival/departure times along `route`.

    Returns (total_duration, total_time_window_violation), where
    total_duration = cumulative driving time + cumulative service time,
    and the violation is the sum of (arrival - latest_arrival) for every
    customer visited after its time window closes.
    """
    departure = 0.0
    total_duration = 0.0
    tw_violation = 0.0
    for idx in range(route.shape[0] - 1):
        u = route[idx]
        v = route[idx + 1]
        travel = duration_matrix[u, v]
        arrival = departure + travel
        total_duration += travel
        if v != DEPOT:
            if has_time_windows:
                if arrival < earliest_arrival[v]:
                    start = earliest_arrival[v]
                elif arrival > latest_arrival[v]:
                    tw_violation += arrival - latest_arrival[v]
                    start = arrival
                else:
                    start = arrival
            else:
                start = arrival
            departure = start + service_times[v]
            total_duration += service_times[v]
        else:
            departure = arrival
    return total_duration, tw_violation


class SolverState:
    """Mutable VRP solution state: routes, loads, durations, objective.

    `routes` is a list of routes; each route is a list of node indices
    that starts and ends with the depot (index 0), e.g. ``[0, 4, 1, 9, 0]``.
    """

    def __init__(
        self,
        distance_matrix: np.ndarray,
        duration_matrix: np.ndarray,
        demands: np.ndarray,
        service_times: np.ndarray,
        vehicle_capacity: float,
        max_shift_duration: float,
        earliest_arrival: Optional[np.ndarray] = None,
        latest_arrival: Optional[np.ndarray] = None,
        penalty_weight: float = 100.0,
        tw_penalty_weight: float = 50.0,
        routes: Optional[Sequence[Sequence[int]]] = None,
    ) -> None:
        self.distance_matrix = np.ascontiguousarray(distance_matrix, dtype=np.float64)
        self.duration_matrix = np.ascontiguousarray(duration_matrix, dtype=np.float64)
        self.demands = np.ascontiguousarray(demands, dtype=np.float64)
        self.service_times = np.ascontiguousarray(service_times, dtype=np.float64)

        if self.distance_matrix.shape != self.duration_matrix.shape:
            raise ValueError("distance_matrix and duration_matrix must have the same shape")
        if self.distance_matrix.shape[0] != self.distance_matrix.shape[1]:
            raise ValueError("distance_matrix must be square")

        self.n = self.distance_matrix.shape[0] - 1  # number of customers (excludes depot)
        self.vehicle_capacity = float(vehicle_capacity)
        self.max_shift_duration = float(max_shift_duration)

        self.has_time_windows = earliest_arrival is not None and latest_arrival is not None
        self.earliest_arrival = (
            np.ascontiguousarray(earliest_arrival, dtype=np.float64)
            if earliest_arrival is not None
            else np.zeros(self.n + 1, dtype=np.float64)
        )
        self.latest_arrival = (
            np.ascontiguousarray(latest_arrival, dtype=np.float64)
            if latest_arrival is not None
            else np.full(self.n + 1, np.inf, dtype=np.float64)
        )

        self.penalty_weight = float(penalty_weight)
        self.tw_penalty_weight = float(tw_penalty_weight)

        # Temporary capacity relaxation factor used by the Phase 1
        # infeasible-space oscillator (app/solver/local_search.py). Always
        # 1.0 while the search is in the feasible phase.
        self.capacity_relaxation_gamma: float = 1.0

        self.routes: list[list[int]] = [list(r) for r in routes] if routes is not None else []

        # Cached per-route diagnostics, refreshed by evaluate().
        self.route_distances: list[float] = []
        self.route_loads: list[float] = []
        self.route_durations: list[float] = []
        self.route_tw_violations: list[float] = []

        # Cached aggregate objective terms, refreshed by evaluate().
        self.routing_distance_cost: float = 0.0
        self.total_capacity_excess: float = 0.0
        self.total_time_window_violation: float = 0.0
        self.total_duration_excess: float = 0.0
        self.total_cost: float = math.inf

        if self.routes:
            self.evaluate()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def build_initial_solution(self, method: str = "savings") -> "SolverState":
        """Populate `self.routes` with a greedy initial solution.

        `method` is either "savings" (Clarke-Wright parallel savings) or
        "nearest_neighbor".
        """
        if method == "savings":
            self._clarke_wright_construction()
        elif method == "nearest_neighbor":
            self._nearest_neighbor_construction()
        else:
            raise ValueError(f"Unknown construction method: {method!r}")
        self.evaluate()
        return self

    def _nearest_neighbor_construction(self) -> None:
        unassigned = set(range(1, self.n + 1))
        routes: list[list[int]] = []

        while unassigned:
            route = [DEPOT]
            load = 0.0
            current = DEPOT
            while True:
                feasible_candidates = [
                    c for c in unassigned if load + self.demands[c] <= self.vehicle_capacity
                ]
                if not feasible_candidates:
                    break
                nxt = min(feasible_candidates, key=lambda c: self.distance_matrix[current, c])
                route.append(nxt)
                load += self.demands[nxt]
                unassigned.remove(nxt)
                current = nxt
            route.append(DEPOT)
            routes.append(route)

        self.routes = routes

    def _clarke_wright_construction(self) -> None:
        if self.n == 0:
            self.routes = []
            return

        # Start with one route per customer: depot -> customer -> depot.
        routes: dict[int, list[int]] = {c: [DEPOT, c, DEPOT] for c in range(1, self.n + 1)}
        route_of: dict[int, int] = {c: c for c in range(1, self.n + 1)}

        # Directed savings for merging route ending at i with route
        # starting at j: s(i, j) = d(i, 0) + d(0, j) - d(i, j). Using the
        # directed distance matrix keeps this correct for asymmetric costs.
        savings: list[tuple[float, int, int]] = []
        for i in range(1, self.n + 1):
            for j in range(1, self.n + 1):
                if i == j:
                    continue
                s = (
                    self.distance_matrix[i, DEPOT]
                    + self.distance_matrix[DEPOT, j]
                    - self.distance_matrix[i, j]
                )
                savings.append((s, i, j))
        savings.sort(key=lambda t: -t[0])

        for _, i, j in savings:
            r_i = route_of.get(i)
            r_j = route_of.get(j)
            if r_i is None or r_j is None or r_i == r_j:
                continue
            route_i = routes[r_i]
            route_j = routes[r_j]
            # Only merge if i is the last customer of its route (adjacent
            # to the closing depot) and j is the first customer of its
            # route (adjacent to the opening depot); this is the standard
            # Clarke-Wright merge precondition.
            if route_i[-2] != i or route_j[1] != j:
                continue

            merged_load = self._route_load_from_customers(route_i) + self._route_load_from_customers(
                route_j
            )
            if merged_load > self.vehicle_capacity:
                continue

            merged = route_i[:-1] + route_j[1:]
            del routes[r_j]
            routes[r_i] = merged
            for c in merged[1:-1]:
                route_of[c] = r_i

        self.routes = list(routes.values())

    def _route_load_from_customers(self, route: Sequence[int]) -> float:
        return float(sum(self.demands[c] for c in route[1:-1]))

    # ------------------------------------------------------------------
    # Per-route evaluation (numba-accelerated kernels)
    # ------------------------------------------------------------------

    def route_distance(self, route: Sequence[int]) -> float:
        arr = np.asarray(route, dtype=np.int64)
        return float(_route_distance_njit(arr, self.distance_matrix))

    def route_load(self, route: Sequence[int]) -> float:
        arr = np.asarray(route, dtype=np.int64)
        return float(_route_load_njit(arr, self.demands))

    def route_duration_and_tw_violation(self, route: Sequence[int]) -> tuple[float, float]:
        arr = np.asarray(route, dtype=np.int64)
        duration, violation = _route_duration_and_tw_violation_njit(
            arr,
            self.duration_matrix,
            self.service_times,
            self.earliest_arrival,
            self.latest_arrival,
            self.has_time_windows,
        )
        return float(duration), float(violation)

    def effective_capacity(self) -> float:
        """Capacity limit after the Phase 1 gamma relaxation, if any."""
        return self.vehicle_capacity * self.capacity_relaxation_gamma

    def penalized_route_cost(self, route: Sequence[int]) -> float:
        """Distance + penalties for a single route, under the current
        (possibly gamma-relaxed) capacity limit."""
        if len(route) <= 2:
            return 0.0
        dist = self.route_distance(route)
        load = self.route_load(route)
        duration, tw_violation = self.route_duration_and_tw_violation(route)
        excess = max(0.0, load - self.effective_capacity())
        return dist + self.penalty_weight * excess + self.tw_penalty_weight * tw_violation

    # ------------------------------------------------------------------
    # Full-state evaluation
    # ------------------------------------------------------------------

    def evaluate(self) -> float:
        """Recompute all cached per-route and aggregate fields.

        total_cost = routing_distance_cost
                     + penalty_weight * total_capacity_excess
                     + tw_penalty_weight * total_time_window_violation
        """
        self.route_distances = []
        self.route_loads = []
        self.route_durations = []
        self.route_tw_violations = []

        total_distance = 0.0
        total_capacity_excess = 0.0
        total_tw_violation = 0.0
        total_duration_excess = 0.0
        capacity_limit = self.effective_capacity()

        for route in self.routes:
            dist = self.route_distance(route)
            load = self.route_load(route)
            duration, tw_violation = self.route_duration_and_tw_violation(route)

            self.route_distances.append(dist)
            self.route_loads.append(load)
            self.route_durations.append(duration)
            self.route_tw_violations.append(tw_violation)

            total_distance += dist
            if load > capacity_limit:
                total_capacity_excess += load - capacity_limit
            if duration > self.max_shift_duration:
                total_duration_excess += duration - self.max_shift_duration
            total_tw_violation += tw_violation

        self.routing_distance_cost = total_distance
        self.total_capacity_excess = total_capacity_excess
        self.total_time_window_violation = total_tw_violation
        self.total_duration_excess = total_duration_excess

        self.total_cost = (
            total_distance
            + self.penalty_weight * total_capacity_excess
            + self.tw_penalty_weight * total_tw_violation
        )
        return self.total_cost

    def true_capacity_excess(self) -> float:
        """Total capacity overload measured against the *real*
        `vehicle_capacity`, ignoring any Phase 1 gamma relaxation.

        `total_capacity_excess` (used in the penalized objective) is
        measured against the gamma-relaxed limit while the oscillator is in
        its infeasible phase; this method is what feasibility and Phase 2
        repair must use. Reads the per-route loads cached by `evaluate()`.
        """
        return float(
            sum(max(0.0, load - self.vehicle_capacity) for load in self.route_loads)
        )

    def is_feasible(self) -> bool:
        """True capacity, shift-duration, and time-window feasibility.

        Capacity is always judged against the real `vehicle_capacity`, never
        the gamma-relaxed limit -- otherwise a relaxed-capacity state would
        be mistaken for a feasible one during Phase 1's infeasible phase.

        Shift-duration excess is tracked (`total_duration_excess`) and
        included here even though it is not part of the penalized objective
        formula, per the commercial constraints in CLAUDE.md.
        """
        return (
            self.true_capacity_excess() <= 1e-9
            and self.total_time_window_violation <= 1e-9
            and self.total_duration_excess <= 1e-9
        )

    def visited_customers(self) -> set[int]:
        visited: set[int] = set()
        for route in self.routes:
            visited.update(route[1:-1])
        return visited

    def copy(self) -> "SolverState":
        new_state = SolverState(
            self.distance_matrix,
            self.duration_matrix,
            self.demands,
            self.service_times,
            self.vehicle_capacity,
            self.max_shift_duration,
            self.earliest_arrival if self.has_time_windows else None,
            self.latest_arrival if self.has_time_windows else None,
            self.penalty_weight,
            self.tw_penalty_weight,
            routes=[route[:] for route in self.routes],
        )
        new_state.capacity_relaxation_gamma = self.capacity_relaxation_gamma
        new_state.evaluate()
        return new_state
