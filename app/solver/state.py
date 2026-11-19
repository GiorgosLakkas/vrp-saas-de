"""
Solution state for the VRP solver.

Owns:
- Route arrays (vehicle slot -> ordered list of node indices, depot = 0).
- Per-route trackers: load, distance, shift duration, time-window violation.
- The penalized objective:

      total_cost = routing_distance
                   + penalty_weight          * total_capacity_excess
                   + tw_penalty_weight       * total_time_window_violation
                   + duration_penalty_weight * total_duration_excess

- Greedy initial-solution construction (Clarke-Wright savings, nearest neighbor).

Shift duration (what `route_durations` holds)
---------------------------------------------
The vehicle leaves the depot at t = 0 and the shift ends when it is back:

    work  = driving + customer service + idle waiting
    shift = work + mandatory break (only if `enforce_arbzg_breaks`)

Waiting is counted: a vehicle arriving before `earliest_arrival` idles until it,
i.e. `start_service = max(arrival, earliest_arrival)`. Because the departure is
fixed at t = 0, windows are measured from shift start and no departure-time
shifting is attempted. The German Working Hours Act (ArbZG) break rule: work
above 6 h (21,600 s) adds a 30 min (1,800 s) break; above 9 h (32,400 s) the
total break is 45 min (2,700 s). The break lengthens the SHIFT; it is not
scheduled at a point in the route, so individual arrival times (and therefore
time windows) are not delayed by it.

Fleet model
-----------
Two modes:
- Flexible (default, `route_capacities`/`max_vehicles` omitted): any number of
  routes, one `vehicle_capacity`; emptied routes are dropped.
- Fixed fleet (`route_capacities` or `max_vehicles` given): EXACTLY one route per
  vehicle slot, empty routes included. Local search can move a customer into an
  empty slot (opening a route) but can never exceed the fleet. Slot `r` has
  capacity `route_capacities[r]` (sorted descending); `canonicalize_routes()`
  relabels routes so heavier ones sit on larger vehicles, which never increases
  cost (rearrangement inequality).

Rules (see CLAUDE.md):
- No Euclidean/haversine distance: every cost reads `distance_matrix[i, j]` /
  `duration_matrix[i, j]` (asymmetric; node 0 = depot, 1..N = customers).
- Hot-path kernels are numba `@njit`.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np
from numba import njit

DEPOT = 0

# German Working Hours Act (ArbZG) section 4 break rule, in seconds.
ARBZG_FIRST_BREAK_AFTER_S = 21_600.0
ARBZG_FIRST_BREAK_S = 1_800.0
ARBZG_SECOND_BREAK_AFTER_S = 32_400.0
ARBZG_SECOND_BREAK_S = 2_700.0  # total break (not additional) above 9 h

NO_SHIFT_LIMIT_S = 1.0e8
"""A `max_shift_duration` at or above this means 'no shift limit' (skips shift
bookkeeping in the numba scans and the Phase 2 model)."""


def arbzg_break_seconds(work_seconds: float) -> float:
    """Mandatory ArbZG break for `work_seconds` of work (driving + service +
    waiting). Boundaries are exclusive: exactly 6 h needs no break."""
    if work_seconds > ARBZG_SECOND_BREAK_AFTER_S:
        return ARBZG_SECOND_BREAK_S
    if work_seconds > ARBZG_FIRST_BREAK_AFTER_S:
        return ARBZG_FIRST_BREAK_S
    return 0.0


# --------------------------------------------------------------------------
# Numba kernels shared by state evaluation, the local-search scans and Phase 2
# --------------------------------------------------------------------------


@njit(cache=True, nogil=True)
def _shift_seconds(work, enforce):
    """Shift length for `work` seconds of work: work plus the ArbZG break when
    enforced. An empty route (work == 0) has no shift."""
    if work <= 0.0:
        return 0.0
    if enforce:
        if work > 32400.0:
            return work + 2700.0
        if work > 21600.0:
            return work + 1800.0
    return work


@njit(cache=True, nogil=True)
def _route_distance_njit(route: np.ndarray, distance_matrix: np.ndarray) -> float:
    total = 0.0
    for idx in range(route.shape[0] - 1):
        total += distance_matrix[route[idx], route[idx + 1]]
    return total


@njit(cache=True, nogil=True)
def _route_load_njit(route: np.ndarray, demands: np.ndarray) -> float:
    total = 0.0
    for idx in range(1, route.shape[0] - 1):
        total += demands[route[idx]]
    return total


@njit(cache=True, nogil=True)
def _route_duration_and_tw_violation_njit(
    route: np.ndarray,
    duration_matrix: np.ndarray,
    service_times: np.ndarray,
    earliest_arrival: np.ndarray,
    latest_arrival: np.ndarray,
    has_time_windows: bool,
) -> tuple[float, float]:
    """Propagate arrival/departure times along `route`.

    Returns (work_seconds, total_time_window_violation) where
    work_seconds = driving + service + idle waiting, i.e. the clock when the
    vehicle is back at the depot (it leaves at t = 0). A customer reached
    before `earliest_arrival` makes the vehicle wait until it; one reached
    after `latest_arrival` adds the lateness to the violation and the delay
    carries on to every later stop. A route with no customers has no duration.
    """
    if route.shape[0] <= 2:
        return 0.0, 0.0
    departure = 0.0
    total = 0.0
    tw_violation = 0.0
    for idx in range(route.shape[0] - 1):
        u = route[idx]
        v = route[idx + 1]
        travel = duration_matrix[u, v]
        arrival = departure + travel
        total += travel
        if v != DEPOT:
            start = arrival
            if has_time_windows:
                if arrival < earliest_arrival[v]:
                    start = earliest_arrival[v]
                    total += start - arrival  # idle waiting
                elif arrival > latest_arrival[v]:
                    tw_violation += arrival - latest_arrival[v]
            departure = start + service_times[v]
            total += service_times[v]
        else:
            departure = arrival
    return total, tw_violation


class SolverState:
    """Mutable VRP solution state: routes, loads, shift durations, objective.

    `routes` is a list of routes; each starts and ends with the depot (0),
    e.g. ``[0, 4, 1, 9, 0]``. In fixed-fleet mode it always has exactly
    `max_vehicles` entries (an empty route is ``[0, 0]``).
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
        *,
        duration_penalty_weight: float = 50.0,
        route_capacities: Optional[Sequence[float]] = None,
        max_vehicles: Optional[int] = None,
        route_shift_limits: Optional[Sequence[float]] = None,
        enforce_arbzg_breaks: bool = False,
    ) -> None:
        self.distance_matrix = np.ascontiguousarray(distance_matrix, dtype=np.float64)
        self.duration_matrix = np.ascontiguousarray(duration_matrix, dtype=np.float64)
        self.demands = np.ascontiguousarray(demands, dtype=np.float64)
        self.service_times = np.ascontiguousarray(service_times, dtype=np.float64)

        if self.distance_matrix.shape != self.duration_matrix.shape:
            raise ValueError("distance_matrix and duration_matrix must have the same shape")
        if self.distance_matrix.shape[0] != self.distance_matrix.shape[1]:
            raise ValueError("distance_matrix must be square")

        self.n = self.distance_matrix.shape[0] - 1  # customers (excludes depot)
        self.vehicle_capacity = float(vehicle_capacity)
        self.max_shift_duration = float(max_shift_duration)
        self.enforce_arbzg_breaks = bool(enforce_arbzg_breaks)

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
        self.duration_penalty_weight = float(duration_penalty_weight)

        # Fixed-fleet configuration -----------------------------------------
        self.fixed_fleet = route_capacities is not None or max_vehicles is not None
        self.route_capacities: Optional[np.ndarray] = None
        self.route_shift_limits: Optional[np.ndarray] = None
        if route_shift_limits is not None and not self.fixed_fleet:
            raise ValueError("route_shift_limits require a fixed fleet")
        if route_capacities is not None:
            raw_caps = np.asarray(route_capacities, dtype=np.float64)
            if raw_caps.ndim != 1:
                raise ValueError("route_capacities must be one-dimensional")
            order = np.argsort(-raw_caps, kind="stable")
            caps = raw_caps[order].copy()
            if caps.size == 0 or np.any(caps <= 0.0):
                raise ValueError("route_capacities must be non-empty and positive")
            if max_vehicles is not None and int(max_vehicles) != caps.size:
                raise ValueError("max_vehicles must equal len(route_capacities)")
            self.route_capacities = caps
        elif max_vehicles is not None:
            if int(max_vehicles) < 1:
                raise ValueError("max_vehicles must be >= 1")
            self.route_capacities = np.full(int(max_vehicles), self.vehicle_capacity)
        self.max_vehicles: Optional[int] = (
            int(self.route_capacities.size) if self.route_capacities is not None else None
        )
        if self.route_capacities is not None:
            self.vehicle_capacity = float(self.route_capacities[0])  # largest vehicle

        if route_shift_limits is not None:
            shifts = np.asarray(route_shift_limits, dtype=np.float64)
            if shifts.shape != (self.max_vehicles,) or np.any(np.isnan(shifts)) or np.any(shifts <= 0):
                raise ValueError("route_shift_limits must contain one positive limit per vehicle")
            # Keep limits paired with capacities under the stable fleet sort.
            if route_capacities is not None:
                shifts = shifts[order]
            self.route_shift_limits = np.minimum(shifts, NO_SHIFT_LIMIT_S).copy()

        # Phase 1 capacity relaxation (1.0 outside the infeasible phase).
        self.capacity_relaxation_gamma: float = 1.0

        self.routes: list[list[int]] = [list(r) for r in routes] if routes is not None else []
        if self.fixed_fleet and self.routes:
            self._pad_to_fleet()

        # Cached per-route diagnostics and objective terms, set by evaluate().
        self.route_distances: list[float] = []
        self.route_loads: list[float] = []
        self.route_work_seconds: list[float] = []
        self.route_durations: list[float] = []
        self.route_tw_violations: list[float] = []

        self.routing_distance_cost: float = 0.0
        self.total_capacity_excess: float = 0.0
        self.total_time_window_violation: float = 0.0
        self.total_duration_excess: float = 0.0
        self.total_cost: float = math.inf

        if self.routes:
            self.evaluate()

    # ------------------------------------------------------------------
    # Fleet helpers
    # ------------------------------------------------------------------

    def _pad_to_fleet(self) -> None:
        assert self.max_vehicles is not None
        if len(self.routes) > self.max_vehicles:
            raise ValueError(
                f"{len(self.routes)} routes but only {self.max_vehicles} vehicle slot(s)"
            )
        while len(self.routes) < self.max_vehicles:
            self.routes.append([DEPOT, DEPOT])

    def true_capacities(self) -> np.ndarray:
        """Real capacity of each route slot (ignores the gamma relaxation)."""
        count = len(self.routes)
        if self.route_capacities is not None:
            if count > self.route_capacities.size:
                raise ValueError("more routes than vehicle slots")
            return self.route_capacities[:count].copy()
        return np.full(count, self.vehicle_capacity, dtype=np.float64)

    def effective_capacities(self) -> np.ndarray:
        """Per-route capacity under the current Phase 1 gamma relaxation."""
        return self.true_capacities() * self.capacity_relaxation_gamma

    def effective_capacity(self) -> float:
        """Scalar capacity limit (largest vehicle) under the gamma relaxation."""
        return self.vehicle_capacity * self.capacity_relaxation_gamma

    def capacity_of(self, slot: Optional[int], effective: bool = True) -> float:
        """Capacity of route slot `slot` (None = the single flexible-mode limit)."""
        gamma = self.capacity_relaxation_gamma if effective else 1.0
        if self.route_capacities is not None and slot is not None:
            return float(self.route_capacities[slot]) * gamma
        return self.vehicle_capacity * gamma

    def shift_limits(self) -> np.ndarray:
        """Shift limit for every current slot; scalar mode remains backward compatible."""
        if self.route_shift_limits is not None:
            return self.route_shift_limits[:len(self.routes)].copy()
        return np.full(len(self.routes), self.max_shift_duration, dtype=np.float64)

    def shift_limit_of(self, slot: Optional[int]) -> float:
        if self.route_shift_limits is not None:
            if slot is None:
                return float(np.max(self.route_shift_limits))
            return float(self.route_shift_limits[slot])
        return self.max_shift_duration

    def _mixed_shift_limits(self) -> bool:
        return (self.route_shift_limits is not None
                and bool(np.any(self.route_shift_limits != self.route_shift_limits[0])))

    def _assign_initial_routes(self) -> None:
        """Match intact constructed routes to capacity AND shift-compatible slots.

        Augmenting paths maximize feasible matches; remaining routes go into
        remaining slots by least penalized cost. No customer is dropped.
        """
        assert self.route_capacities is not None
        assert self.route_shift_limits is not None
        routes = self.routes
        loads = [self.route_load(route) for route in routes]
        durations = [self.route_duration_and_tw_violation(route)[0] for route in routes]
        candidates = [
            [slot for slot in range(len(routes))
             if loads[i] <= self.route_capacities[slot] + 1e-9
             and durations[i] <= self.route_shift_limits[slot] + 1e-9]
            for i in range(len(routes))
        ]
        owners = [-1] * len(routes)

        def augment(i: int, seen: set[int]) -> bool:
            for slot in candidates[i]:
                if slot in seen:
                    continue
                seen.add(slot)
                if owners[slot] < 0 or augment(owners[slot], seen):
                    owners[slot] = i
                    return True
            return False

        for i in sorted(range(len(routes)), key=lambda j: (len(candidates[j]), -loads[j], j)):
            augment(i, set())
        unmatched = set(range(len(routes))) - set(owners)
        for slot in range(len(routes)):
            if owners[slot] < 0:
                i = min(unmatched, key=lambda j: (self.penalized_route_cost(routes[j], slot), j))
                owners[slot] = i
                unmatched.remove(i)
        self.routes = [routes[i] for i in owners]

    def canonicalize_routes(self) -> None:
        """Fixed fleet: relabel routes so heavier ones occupy larger vehicles
        (empty routes last). Cost-neutral for distance, time windows and shift
        and never increases capacity excess; callers re-evaluate afterwards."""
        if not self.fixed_fleet or self._mixed_shift_limits():
            return  # a load-only relabel can violate a vehicle-specific shift
        loads = [self.route_load(r) if len(r) > 2 else -1.0 for r in self.routes]
        order = sorted(range(len(self.routes)), key=lambda i: -loads[i])
        self.routes = [self.routes[i] for i in order]

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def build_initial_solution(self, method: str = "savings") -> "SolverState":
        """Populate `self.routes` with a greedy initial solution.

        `method` is "savings" (Clarke-Wright) or "nearest_neighbor". In
        fixed-fleet mode the result is reduced to at most `max_vehicles`
        routes (forced merges if needed, which may leave some capacity excess
        for local search / Phase 2 to repair), padded with empty routes and
        canonicalized.
        """
        if method == "savings":
            routes = self._clarke_wright_routes()
        elif method == "nearest_neighbor":
            routes = self._nearest_neighbor_routes()
        else:
            raise ValueError(f"Unknown construction method: {method!r}")
        self.routes = self._finalize_construction(routes)
        self.evaluate()
        return self

    def _construction_capacity(self) -> float:
        return float(self.route_capacities[0]) if self.route_capacities is not None else self.vehicle_capacity

    def _tracks_shift_or_tw(self) -> bool:
        return self.has_time_windows or self.shift_limit_of(None) < NO_SHIFT_LIMIT_S

    def _violations(self, route: Sequence[int]) -> tuple[float, float]:
        """(shift excess, time-window violation) of one route."""
        shift, tw = self.route_duration_and_tw_violation(route)
        return max(0.0, shift - self.shift_limit_of(None)), tw

    def _nearest_neighbor_routes(self) -> list[list[int]]:
        cap = self._construction_capacity()
        unassigned = set(range(1, self.n + 1))
        routes: list[list[int]] = []
        while unassigned:
            route = [DEPOT]
            load = 0.0
            current = DEPOT
            while True:
                candidates = [c for c in unassigned if load + self.demands[c] <= cap]
                if not candidates:
                    break
                nxt = min(candidates, key=lambda c: self.distance_matrix[current, c])
                route.append(nxt)
                load += self.demands[nxt]
                unassigned.remove(nxt)
                current = nxt
            if len(route) == 1:  # a customer larger than any vehicle: give it its own route
                nxt = min(unassigned, key=lambda c: self.distance_matrix[DEPOT, c])
                route.append(nxt)
                unassigned.remove(nxt)
            route.append(DEPOT)
            routes.append(route)
        return routes

    def _matchable(self, loads: Sequence[float]) -> bool:
        """Can routes with these loads still be matched to the fleet's slots?
        Necessary condition (and monotone under merging): the k-th heaviest
        load must not exceed the k-th largest capacity."""
        assert self.route_capacities is not None
        ordered = sorted(loads, reverse=True)
        return all(load <= cap + 1e-9 for load, cap in zip(ordered, self.route_capacities))

    def _clarke_wright_routes(self) -> list[list[int]]:
        if self.n == 0:
            return []
        cap = self._construction_capacity()
        hetero = (
            self.route_capacities is not None
            and float(self.route_capacities[-1]) < float(self.route_capacities[0])
        )
        min_cap = float(self.route_capacities[-1]) if hetero else cap
        check = self._tracks_shift_or_tw()

        routes: dict[int, list[int]] = {c: [DEPOT, c, DEPOT] for c in range(1, self.n + 1)}
        route_of: dict[int, int] = {c: c for c in range(1, self.n + 1)}
        loads: dict[int, float] = {c: float(self.demands[c]) for c in routes}
        viol = {c: self._violations(routes[c]) for c in routes} if check else {}

        # Directed savings for appending route j after route i:
        # s(i, j) = d(i, 0) + d(0, j) - d(i, j)  (correct for asymmetric costs).
        n = self.n
        d = self.distance_matrix
        ii, jj = np.meshgrid(np.arange(1, n + 1), np.arange(1, n + 1), indexing="ij")
        mask = ii != jj
        ii, jj = ii[mask], jj[mask]
        sav = d[ii, DEPOT] + d[DEPOT, jj] - d[ii, jj]
        order = np.argsort(-sav, kind="stable")

        for idx in order:
            i, j = int(ii[idx]), int(jj[idx])
            r_i, r_j = route_of[i], route_of[j]
            if r_i == r_j:
                continue
            route_i, route_j = routes[r_i], routes[r_j]
            if route_i[-2] != i or route_j[1] != j:
                continue  # i must close its route, j must open its route
            merged_load = loads[r_i] + loads[r_j]
            if merged_load > cap + 1e-12:
                continue
            if hetero and merged_load > min_cap:
                rest = [v for k, v in loads.items() if k not in (r_i, r_j)]
                if not self._matchable(rest + [merged_load]):
                    continue
            merged = route_i[:-1] + route_j[1:]
            if check:
                ex, tw = self._violations(merged)
                if ex > viol[r_i][0] + viol[r_j][0] + 1e-9 or tw > viol[r_i][1] + viol[r_j][1] + 1e-9:
                    continue
                viol[r_i] = (ex, tw)
                del viol[r_j]
            del routes[r_j]
            del loads[r_j]
            routes[r_i] = merged
            loads[r_i] = merged_load
            for c in merged[1:-1]:
                route_of[c] = r_i
        return list(routes.values())

    def _finalize_construction(self, routes: list[list[int]]) -> list[list[int]]:
        if not self.fixed_fleet:
            return routes
        assert self.max_vehicles is not None
        routes = self._reduce_routes(routes, self.max_vehicles)
        while len(routes) < self.max_vehicles:
            routes.append([DEPOT, DEPOT])
        self.routes = routes
        if self._mixed_shift_limits():
            self._assign_initial_routes()
        else:
            self.canonicalize_routes()
        return self.routes

    def _reduce_routes(self, routes: list[list[int]], limit: int) -> list[list[int]]:
        """Forced merges down to `limit` routes: dissolve the lightest route,
        inserting each of its customers (heaviest first) where it overloads the
        least and then costs the least. May leave capacity excess; local search
        and Phase 2 repair it."""
        routes = [r[:] for r in routes]
        cap = self._construction_capacity()
        d = self.distance_matrix
        while len(routes) > limit:
            loads = [float(self.demands[r[1:-1]].sum()) for r in routes]
            lightest = min(range(len(routes)), key=lambda k: loads[k])
            victim = routes.pop(lightest)
            loads.pop(lightest)
            for c in sorted(victim[1:-1], key=lambda x: -self.demands[x]):
                best = None
                for k, route in enumerate(routes):
                    over = max(0.0, loads[k] + self.demands[c] - cap)
                    for p in range(len(route) - 1):
                        a, b = route[p], route[p + 1]
                        cost = d[a, c] + d[c, b] - (d[a, b] if len(route) > 2 else 0.0)
                        key = (over, cost)
                        if best is None or key < best[0]:
                            best = (key, k, p)
                _, k, p = best
                routes[k] = routes[k][: p + 1] + [c] + routes[k][p + 1 :]
                loads[k] += self.demands[c]
        return routes

    # ------------------------------------------------------------------
    # Per-route evaluation (numba kernels)
    # ------------------------------------------------------------------

    def route_distance(self, route: Sequence[int]) -> float:
        arr = np.asarray(route, dtype=np.int64)
        return float(_route_distance_njit(arr, self.distance_matrix))

    def route_load(self, route: Sequence[int]) -> float:
        arr = np.asarray(route, dtype=np.int64)
        return float(_route_load_njit(arr, self.demands))

    def route_work_and_tw_violation(self, route: Sequence[int]) -> tuple[float, float]:
        """(work seconds = driving + service + waiting, time-window violation)."""
        arr = np.asarray(route, dtype=np.int64)
        work, violation = _route_duration_and_tw_violation_njit(
            arr,
            self.duration_matrix,
            self.service_times,
            self.earliest_arrival,
            self.latest_arrival,
            self.has_time_windows,
        )
        return float(work), float(violation)

    def route_duration_and_tw_violation(self, route: Sequence[int]) -> tuple[float, float]:
        """(SHIFT seconds, time-window violation). Shift = work + the ArbZG
        break when `enforce_arbzg_breaks` is on."""
        work, violation = self.route_work_and_tw_violation(route)
        return float(_shift_seconds(work, self.enforce_arbzg_breaks)), violation

    def penalized_route_cost(self, route: Sequence[int], slot: Optional[int] = None) -> float:
        """Distance + penalties of one route placed in vehicle slot `slot`
        (capacity under the current gamma relaxation)."""
        if len(route) <= 2:
            return 0.0
        dist = self.route_distance(route)
        load = self.route_load(route)
        shift, tw = self.route_duration_and_tw_violation(route)
        cap_excess = max(0.0, load - self.capacity_of(slot))
        dur_excess = max(0.0, shift - self.shift_limit_of(slot))
        return (
            dist
            + self.penalty_weight * cap_excess
            + self.tw_penalty_weight * tw
            + self.duration_penalty_weight * dur_excess
        )

    # ------------------------------------------------------------------
    # Full-state evaluation
    # ------------------------------------------------------------------

    def evaluate(self) -> float:
        """Recompute all cached per-route and aggregate fields.

        total_cost = routing_distance_cost
                     + penalty_weight          * total_capacity_excess
                     + tw_penalty_weight       * total_time_window_violation
                     + duration_penalty_weight * total_duration_excess
        """
        self.route_distances = []
        self.route_loads = []
        self.route_work_seconds = []
        self.route_durations = []
        self.route_tw_violations = []

        total_distance = 0.0
        total_capacity_excess = 0.0
        total_tw_violation = 0.0
        total_duration_excess = 0.0
        caps = self.effective_capacities()

        for r, route in enumerate(self.routes):
            if len(route) <= 2:  # empty slot: nothing driven, nothing loaded
                self.route_distances.append(0.0)
                self.route_loads.append(0.0)
                self.route_work_seconds.append(0.0)
                self.route_durations.append(0.0)
                self.route_tw_violations.append(0.0)
                continue
            dist = self.route_distance(route)
            load = self.route_load(route)
            work, tw_violation = self.route_work_and_tw_violation(route)
            shift = float(_shift_seconds(work, self.enforce_arbzg_breaks))

            self.route_distances.append(dist)
            self.route_loads.append(load)
            self.route_work_seconds.append(work)
            self.route_durations.append(shift)
            self.route_tw_violations.append(tw_violation)

            total_distance += dist
            if load > caps[r]:
                total_capacity_excess += load - caps[r]
            limit = self.shift_limit_of(r)
            if shift > limit:
                total_duration_excess += shift - limit
            total_tw_violation += tw_violation

        self.routing_distance_cost = total_distance
        self.total_capacity_excess = total_capacity_excess
        self.total_time_window_violation = total_tw_violation
        self.total_duration_excess = total_duration_excess

        self.total_cost = (
            total_distance
            + self.penalty_weight * total_capacity_excess
            + self.tw_penalty_weight * total_tw_violation
            + self.duration_penalty_weight * total_duration_excess
        )
        return self.total_cost

    def true_capacity_excess(self) -> float:
        """Total overload against the REAL slot capacities, ignoring the gamma
        relaxation. `total_capacity_excess` (used in the objective) is measured
        against the relaxed limit during Phase 1's infeasible phase; feasibility
        and Phase 2 must use this. Reads the loads cached by `evaluate()`."""
        caps = self.true_capacities()
        return float(
            sum(max(0.0, load - caps[r]) for r, load in enumerate(self.route_loads))
        )

    def is_feasible(self) -> bool:
        """True capacity, shift-duration and time-window feasibility.

        Capacity is judged against the real slot capacities, never the
        gamma-relaxed limit; the shift includes waiting (and the ArbZG break
        when enforced)."""
        return (
            self.true_capacity_excess() <= 1e-9
            and self.total_time_window_violation <= 1e-9
            and self.total_duration_excess <= 1e-9
        )

    def active_routes(self) -> list[list[int]]:
        """Routes that serve at least one customer."""
        return [r for r in self.routes if len(r) > 2]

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
            duration_penalty_weight=self.duration_penalty_weight,
            route_capacities=self.route_capacities,
            route_shift_limits=self.route_shift_limits,
            enforce_arbzg_breaks=self.enforce_arbzg_breaks,
        )
        new_state.capacity_relaxation_gamma = self.capacity_relaxation_gamma
        new_state.evaluate()
        return new_state
