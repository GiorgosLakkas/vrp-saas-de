"""Independent, OPTIONAL CVRP reference adapters for Sprint 10C.

The comparison is deliberately restricted to the *shared* CVRP subset:
- one depot; required deliveries; fixed heterogeneous vehicle capacities
- directed, integer-valued distance matrix in metres
- distance-only objective, no time windows, shift, break or overflow costs.

Do not import these modules from app/solver/. The libraries are optional,
benchmark-only dependencies and NOT used in production optimization.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

import numpy as np

from app.solver.engine import EngineConfig, SolverEngine
from app.solver.local_search import Phase1Config
from benchmarks.fixtures import BenchmarkCase


@dataclass
class ReferenceResult:
    status: str            # solution | no_solution
    routes: list[tuple[int, list[int]]]
    setup_seconds: float
    solve_seconds: float
    engine_profile: dict | None = None


def normalized_cvrp(case: BenchmarkCase) -> tuple[np.ndarray, np.ndarray, list[int]]:
    """Normalize all engines to exactly the same integer CVRP input.

    The original generated floating-point matrix is rounded to nearest
    metre, and ALL engines, including RoutePilot, solve this exact matrix.
    """
    if case.profile != "capacity" or case.earliest is not None or case.latest is not None:
        raise ValueError("Only capacity-only CVRP is comparable at Sprint 10C")
    if case.breaks or case.departure_min != case.departure_max:
        raise ValueError("Time/break/departure constraints are out of scope")
    dist = np.rint(case.distance_matrix).astype(np.int64)
    np.fill_diagonal(dist, 0)
    demand = np.rint(case.demands).astype(np.int64)
    capacities = [int(round(x)) for x in case.capacities]
    if not np.allclose(case.demands, demand) or not np.allclose(case.capacities, capacities):
        raise ValueError("This CVRP comparison needs integral demands and capacities")
    return dist, demand, capacities


def solve_routepilot(case: BenchmarkCase, budget: float) -> ReferenceResult:
    dist, demand, caps = normalized_cvrp(case)
    t0 = time.perf_counter()
    # Duration is irrelevant to the CVRP subset; no time windows, shift
    # limit or breaks are active. Every algorithm gets the exact same
    # rounded distance costs.
    engine = SolverEngine(
        dist.astype(np.float64), case.duration_matrix,
        demand.astype(np.float64), np.zeros(case.size + 1),
        float(caps[0]), 1e9, route_capacities=caps,
        route_shift_limits=[1e9] * len(caps),
        config=EngineConfig(
            time_budget_seconds=budget,
            max_iterations=1_000_000,
            phase1=Phase1Config(seed=case.seed),
        ),
    )
    setup = time.perf_counter() - t0
    start = time.perf_counter()
    state = engine.solve()
    elapsed = time.perf_counter() - start
    return ReferenceResult(
        status="solution" if state.is_feasible() else "no_solution",
        routes=[(slot, list(route)) for slot, route in enumerate(state.routes)
                if len(route) > 2],
        setup_seconds=setup, solve_seconds=elapsed,
        engine_profile={
            "construction_seconds": engine.stats.construction_seconds,
            "initial_repair_seconds": engine.stats.initial_repair_seconds,
            "oscillator_setup_seconds": engine.stats.oscillator_setup_seconds,
            "phase1_seconds": engine.stats.phase1_seconds,
            "phase1_step_seconds": engine.stats.phase1_step_seconds,
            "longest_phase1_step_seconds": engine.stats.longest_phase1_step_seconds,
            "phase1_steps_crossing_deadline": engine.stats.phase1_steps_crossing_deadline,
            "finalization_seconds": engine.stats.finalization_seconds,
            "repair_seconds": engine.stats.repair_seconds,
            "repair_precompute_seconds": engine.stats.repair_precompute_seconds,
            "repair_model_seconds": engine.stats.repair_model_seconds,
            "repair_highs_setup_seconds": engine.stats.repair_highs_setup_seconds,
            "repair_warm_start_seconds": engine.stats.repair_warm_start_seconds,
            "repair_solver_seconds": engine.stats.repair_solver_seconds,
            "repair_postprocess_seconds": engine.stats.repair_postprocess_seconds,
            "repair_calls": engine.stats.repair_calls,
            "iterations": engine.stats.iterations,
            "stopped_by": engine.stats.stopped_by,
            "construction_exceeded_loop_deadline": engine.stats.construction_exceeded_loop_deadline,
            "budget_overrun_seconds": engine.stats.budget_overrun_seconds,
        },
    )


def solve_ortools(case: BenchmarkCase, budget: float) -> ReferenceResult:
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    dist, demands, caps = normalized_cvrp(case)
    t0 = time.perf_counter()
    manager = pywrapcp.RoutingIndexManager(case.size + 1, len(caps), 0)
    routing = pywrapcp.RoutingModel(manager)

    def edge_cost(frm, to):
        return int(dist[manager.IndexToNode(frm), manager.IndexToNode(to)])

    cost_cb = routing.RegisterTransitCallback(edge_cost)
    routing.SetArcCostEvaluatorOfAllVehicles(cost_cb)

    def demand_cost(idx):
        return int(demands[manager.IndexToNode(idx)])

    load_cb = routing.RegisterUnaryTransitCallback(demand_cost)
    routing.AddDimensionWithVehicleCapacity(load_cb, 0, caps, True, "Capacity")
    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = (
        routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    )
    params.local_search_metaheuristic = (
        routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    )
    params.time_limit.FromMilliseconds(max(1, int(budget * 1000)))
    params.log_search = False
    setup = time.perf_counter() - t0
    start = time.perf_counter()
    solution = routing.SolveWithParameters(params)
    elapsed = time.perf_counter() - start
    if solution is None:
        return ReferenceResult("no_solution", [], setup, elapsed)

    routes: list[tuple[int, list[int]]] = []
    for vehicle in range(len(caps)):
        idx = routing.Start(vehicle)
        nodes = [0]
        while not routing.IsEnd(idx):
            idx = solution.Value(routing.NextVar(idx))
            nodes.append(int(manager.IndexToNode(idx)))
        if len(nodes) > 2:
            routes.append((vehicle, nodes))
    return ReferenceResult("solution", routes, setup, elapsed)


def solve_pyvrp(case: BenchmarkCase, budget: float) -> ReferenceResult:
    import pyvrp
    import pyvrp.stop

    dist, demands, capacities = normalized_cvrp(case)
    t0 = time.perf_counter()
    model = pyvrp.Model()
    # Location coordinates do not enter the distance objective: every
    # directed arc is explicitly populated from the SAME matrix.
    depot = model.add_depot(model.add_location(0., 0.), name="Depot")
    for slot, cap in enumerate(capacities):
        model.add_vehicle_type(
            num_available=1, capacity=cap,
            start_depot=depot, end_depot=depot,
            name=f"vehicle-{slot}",
        )
    for node in range(1, case.size + 1):
        model.add_client(
            model.add_location(0., 0.),
            delivery=int(demands[node]), name=f"order-{node}",
            required=True,
        )
    # PyVRP uses one depot followed by clients in this model. Its Client
    # activity indices are 0-based, unlike our depot-based node indices.
    locations = model.locations
    for frm in range(case.size + 1):
        for to in range(case.size + 1):
            if frm != to:
                model.add_edge(
                    locations[frm], locations[to], distance=int(dist[frm, to])
                )
    setup = time.perf_counter() - t0
    start = time.perf_counter()
    result = model.solve(
        stop=pyvrp.stop.MaxRuntime(budget),
        seed=case.seed, display=False,
    )
    elapsed = time.perf_counter() - start
    if not result.is_feasible():
        return ReferenceResult("no_solution", [], setup, elapsed)
    routes = []
    for route in result.best.routes():
        nodes = [0]
        for activity in route:
            if not activity.is_depot():
                nodes.append(int(activity.idx) + 1)
        nodes.append(0)
        if len(nodes) > 2:
            routes.append((int(route.vehicle_type()), nodes))
    return ReferenceResult("solution", routes, setup, elapsed)


SOLVERS = {
    "routepilot": solve_routepilot,
    "ortools": solve_ortools,
    "pyvrp": solve_pyvrp,
}


def validate_result(case: BenchmarkCase, result: ReferenceResult) -> tuple[bool, float | None]:
    """Independent directed-edge, partition and per-vehicle capacity check.

    Invalid solutions are rejected, never reported as impressive improvements.
    No-solution is not a proof that the CVRP instance is mathematically infeasible.
    """
    if result.status != "solution":
        if result.status != "no_solution" or result.routes:
            raise ValueError("Invalid reference status / routes")
        return False, None
    dist, demand, caps = normalized_cvrp(case)
    used: set[int] = set()
    visited: list[int] = []
    total = 0
    for slot, seq in result.routes:
        if slot in used or not isinstance(slot, int) or not 0 <= slot < len(caps):
            raise ValueError("Duplicate or invalid vehicle slot")
        used.add(slot)
        if len(seq) < 3 or seq[0] != 0 or seq[-1] != 0 or 0 in seq[1:-1]:
            raise ValueError("Invalid depot endpoints or route")
        for node in seq[1:-1]:
            if not isinstance(node, int) or not 1 <= node <= case.size:
                raise ValueError("Invalid customer index")
            visited.append(node)
        if sum(int(demand[i]) for i in seq[1:-1]) > caps[slot]:
            raise ValueError("Vehicle capacity exceeded")
        total += sum(int(dist[i, j]) for i, j in zip(seq[:-1], seq[1:]))
    if sorted(visited) != list(range(1, case.size + 1)):
        raise ValueError("Missing or duplicate customer")
    if not math.isfinite(result.setup_seconds + result.solve_seconds):
        raise ValueError("Nonfinite timing")
    return True, float(total) / 1000.0
