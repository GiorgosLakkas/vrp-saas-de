"""Best-effort partial-service packing into a heterogeneous fixed fleet.

This is an orchestration service, not a distance/geocoding service. All
distance and timing costs come from caller-supplied asymmetric matrices.
It intentionally keeps vehicle slots fixed: capacities and shift limits stay
paired, and no route is created for an unavailable extra vehicle.

Policy: higher priority orders first, then smaller demands (more deliveries
when priorities tie), then earlier deadlines. Each order is inserted at the
least-capacity-wasting feasible position, using the SAME break/departure
scheduler as the main VRP solver. This is a deterministic heuristic, not a
guarantee of maximum cardinality or mathematical infeasibility proof.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Sequence

import numpy as np

from app.solver.local_search import local_search_step, new_promises_matrix
from app.solver.state import NO_SHIFT_LIMIT_S, SolverState


@dataclass
class OverflowPlan:
    state: SolverState
    unassigned: list[int]
    reasons: dict[int, str]
    initial_distance_m: float
    budget_exhausted: bool


def plan_heterogeneous_overflow(
    distance: np.ndarray,
    duration: np.ndarray,
    demands: np.ndarray,
    service: np.ndarray,
    earliest: np.ndarray | None,
    latest: np.ndarray | None,
    capacities: Sequence[float],
    shift_limits: Sequence[float],
    priorities: Sequence[int],
    enforce_breaks: bool,
    departure_min: float,
    departure_max: float,
    deadline: float,
    *,
    max_refinement_moves: int = 12,
) -> OverflowPlan:
    """Plan a strict subset without inventing extra vehicles or violating rules.

    Node indices refer to the ORIGINAL matrices (0 = depot). Returned
    `unassigned` indices are therefore directly usable by API serialization.
    The caller must still validate/report the unserved orders explicitly.
    """
    n = len(demands) - 1
    if len(capacities) == 0 or len(capacities) != len(shift_limits):
        raise ValueError("One shift limit is required per vehicle slot")
    if len(priorities) != n:
        raise ValueError("One priority is required per customer")
    capacities = [float(c) for c in capacities]
    shift_limits = [min(float(s), NO_SHIFT_LIMIT_S) for s in shift_limits]
    if capacities != sorted(capacities, reverse=True):
        raise ValueError("Vehicle capacities must be in descending slot order")
    state = SolverState(
        distance, duration, demands, service, max(capacities), NO_SHIFT_LIMIT_S,
        earliest_arrival=earliest, latest_arrival=latest,
        route_capacities=capacities, route_shift_limits=shift_limits,
        departure_min=departure_min, departure_max=departure_max,
        enforce_arbzg_breaks=enforce_breaks,
        routes=[[0, 0] for _ in capacities],
    )

    routes = [r[:] for r in state.routes]
    loads = [0.0] * len(routes)
    d = state.distance_matrix
    limits = state.shift_limits()
    opening = state.earliest_arrival
    closing = state.latest_arrival
    ordering = sorted(
        range(1, n + 1),
        key=lambda node: (
            -int(priorities[node - 1]), float(demands[node]),
            float(closing[node]), node,
        ),
    )

    unassigned: list[int] = []
    reasons: dict[int, str] = {}
    exhausted = False
    for index, node in enumerate(ordering):
        if time.perf_counter() >= deadline:
            unassigned.extend(ordering[index:])
            reasons.update({i: "time_budget_exhausted" for i in ordering[index:]})
            exhausted = True
            break
        demand = float(demands[node])
        best = None
        capacity_possible = False
        for slot, route in enumerate(routes):
            if loads[slot] + demand > capacities[slot] + 1e-9:
                continue
            capacity_possible = True
            for pos in range(1, len(route)):
                if time.perf_counter() >= deadline:
                    break
                candidate = route[:pos] + [node] + route[pos:]
                shift, lateness = state.route_duration_and_tw_violation(candidate, slot)
                if shift > limits[slot] + 1e-6 or lateness > 1e-6:
                    continue
                previous_edge = d[route[pos - 1], route[pos]] if len(route) > 2 else 0.0
                extra_distance = (
                    d[route[pos - 1], node] + d[node, route[pos]] - previous_edge
                )
                # Preserve larger-vehicle capacity for orders that require it.
                key = (
                    capacities[slot] - loads[slot] - demand,
                    float(extra_distance), float(shift), slot, pos,
                )
                if best is None or key < best[0]:
                    best = (key, slot, candidate)
            if time.perf_counter() >= deadline:
                break
        if best is None:
            unassigned.append(node)
            if time.perf_counter() >= deadline:
                exhausted = True
                reasons[node] = "time_budget_exhausted"
            else:
                reasons[node] = (
                    "insufficient_remaining_capacity" if not capacity_possible
                    else "no_feasible_insertion_found"
                )
            continue
        _, slot, candidate = best
        routes[slot] = candidate
        loads[slot] += demand

    state.routes = routes
    state.evaluate()
    if not state.is_feasible():
        raise RuntimeError("Overflow planner produced an infeasible assigned route")
    visited = state.visited_customers()
    if len(visited) + len(unassigned) != n or visited.intersection(unassigned):
        raise RuntimeError("Overflow planner lost or duplicated an order")
    initial_distance = state.routing_distance_cost

    # Optional cost polishing: never trade one of the selected customers for
    # a shorter route, and never accept an infeasible move. The Numba scanner
    # works on the same fixed slots, so the vehicle mapping is preserved.
    if max_refinement_moves > 0 and time.perf_counter() < deadline and visited:
        promises = new_promises_matrix(n)
        for _ in range(max_refinement_moves):
            if time.perf_counter() >= deadline:
                break
            move = local_search_step(state, promises, None, state.total_cost, deadline=deadline)
            if move is None:
                break
            trial = state.copy()
            trial.routes = [r[:] for r in move.routes]
            trial.evaluate()
            if (
                not trial.is_feasible() or trial.visited_customers() != visited
                or trial.routing_distance_cost > state.routing_distance_cost + 1e-6
            ):
                break
            state = trial

    return OverflowPlan(
        state=state,
        unassigned=sorted(unassigned),
        reasons=reasons,
        initial_distance_m=initial_distance,
        budget_exhausted=exhausted,
    )
