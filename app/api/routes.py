"""
FastAPI routes for the VRP optimization API.

`POST /api/v1/optimize` accepts a depot, vehicles and orders, obtains the
asymmetric distance/duration matrices via app/services/osrm.py, runs
app/solver/engine.py, and serializes the routes back to the caller.

This layer only maps request/response schemas to and from solver state; no
solver internals and no distance computation belong here (CLAUDE.md).

Fleet mapping:
- If total demand fits the fleet's total capacity the plan is FIXED-FLEET: at
  most one route per vehicle, each planned against its own vehicle's real
  capacity (larger vehicles take heavier routes). No route is ever UNASSIGNED.
  If the orders cannot actually be packed, `feasible=false` with a capacity
  warning.
- If total demand EXCEEDS total fleet capacity no fixed-fleet plan exists. The
  solver then plans freely for the smallest vehicle capacity (so every route fits
  any van), routes are matched largest-load to largest-capacity vehicle, and the
  extras are labelled "UNASSIGNED" with `feasible=false`.
- One shift limit applies to every route: the shortest `max_shift_seconds` among
  the vehicles that set one (a warning says so when they differ).

Shift length = driving + service + idle waiting (+ the ArbZG break when
`solver_config.enforce_arbzg_breaks`), and it is OPTIMIZED: exceeding the limit is
penalized in the objective, not merely reported. The vehicle leaves the depot at
t=0, so time windows are measured from shift start.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from typing import Awaitable, Callable, Literal, Optional

import numpy as np
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator

from app.services.osrm import MatrixResult, fetch_osrm_matrices_ex
from app.solver.engine import EngineConfig, SolverEngine
from app.solver.local_search import Phase1Config
from app.solver.mip_repair import MipRepairConfig

router = APIRouter(prefix="/api/v1", tags=["optimization"])

MAX_ORDERS = 1000
NO_SHIFT_LIMIT_SECONDS = 1.0e12
UNASSIGNED = "UNASSIGNED"

MatrixProvider = Callable[[list[tuple[float, float]], str], Awaitable[MatrixResult]]


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------


class Depot(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    address: Optional[str] = None


class Vehicle(BaseModel):
    id: str = Field(min_length=1)
    capacity: float = Field(gt=0.0)
    max_shift_seconds: Optional[float] = Field(default=None, gt=0.0)


class Order(BaseModel):
    id: str = Field(min_length=1)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    demand: float = Field(ge=0.0)
    service_seconds: float = Field(default=0.0, ge=0.0)
    earliest_seconds: Optional[float] = Field(default=None, ge=0.0)
    latest_seconds: Optional[float] = Field(default=None, ge=0.0)

    @model_validator(mode="after")
    def _window_is_ordered(self) -> "Order":
        if (
            self.earliest_seconds is not None
            and self.latest_seconds is not None
            and self.earliest_seconds > self.latest_seconds
        ):
            raise ValueError(f"order {self.id!r}: earliest_seconds must not exceed latest_seconds")
        return self


class SolverConfigIn(BaseModel):
    max_iterations: int = Field(default=1500, ge=1, le=1_000_000)
    time_limit_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    """Budget for the WHOLE request (matrix fetch + solve)."""
    a_param: Literal[1, 2] = 2
    """Phase 2 micro-surgery: max customers moved out of / into a route per round."""
    enforce_arbzg_breaks: bool = False
    """German Working Hours Act: add a 30 min break to routes with more than 6 h
    of work (driving + service + waiting) and 45 min in total above 9 h. The break
    lengthens the shift; it does not delay individual stop arrival times."""


class OptimizationRequest(BaseModel):
    depot: Depot
    vehicles: list[Vehicle] = Field(min_length=1)
    orders: list[Order] = Field(min_length=1, max_length=MAX_ORDERS)
    solver_config: SolverConfigIn = Field(default_factory=SolverConfigIn)

    @model_validator(mode="after")
    def _semantic_checks(self) -> "OptimizationRequest":
        for label, items in (("vehicle", self.vehicles), ("order", self.orders)):
            ids = [item.id for item in items]
            if len(set(ids)) != len(ids):
                raise ValueError(f"duplicate {label} ids")
        biggest = max(v.capacity for v in self.vehicles)
        too_big = [o.id for o in self.orders if o.demand > biggest]
        if too_big:
            raise ValueError(
                f"order(s) {too_big[:5]} exceed the largest vehicle capacity ({biggest}) "
                "and can never be served"
            )
        return self


class RouteOut(BaseModel):
    vehicle_id: str
    stop_ids: list[str]
    total_load: float
    total_distance_km: float
    total_duration_seconds: float
    """Shift length: driving + service + idle waiting, plus the ArbZG break when
    `enforce_arbzg_breaks` is on."""


class OptimizationResponse(BaseModel):
    feasible: bool
    initial_distance_km: float
    optimized_distance_km: float
    savings_percent: float
    solve_time_ms: float
    routes: list[RouteOut]
    warnings: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# Dependencies (overridable in tests / deployments)
# --------------------------------------------------------------------------


def get_osrm_base_url() -> str:
    """OSRM server URL from $OSRM_BASE_URL; empty means offline (Haversine fallback)."""
    return os.environ.get("OSRM_BASE_URL", "")


def get_matrix_provider() -> MatrixProvider:
    return fetch_osrm_matrices_ex


# --------------------------------------------------------------------------
# Endpoint
# --------------------------------------------------------------------------


@router.post("/optimize", response_model=OptimizationResponse)
async def optimize(
    request: OptimizationRequest,
    osrm_base_url: str = Depends(get_osrm_base_url),
    matrix_provider: MatrixProvider = Depends(get_matrix_provider),
) -> OptimizationResponse:
    t_request = time.perf_counter()
    cfg = request.solver_config
    orders = request.orders
    n = len(orders)
    warnings: list[str] = []

    # -- matrices: index 0 = depot, 1..N = orders, in request order -----------
    coordinates = [(request.depot.lon, request.depot.lat)] + [(o.lon, o.lat) for o in orders]
    matrices = await matrix_provider(coordinates, osrm_base_url)
    duration, distance = matrices.duration_matrix, matrices.distance_matrix
    if duration.shape != (n + 1, n + 1) or distance.shape != (n + 1, n + 1):
        raise HTTPException(status_code=502, detail="matrix provider returned wrong-sized matrices")
    if matrices.source == "fallback":
        warnings.append(
            f"Road distances are estimates (Haversine x 1.35 at 35 km/h): {matrices.note}"
        )
    elif matrices.note:
        warnings.append(matrices.note)

    # -- solver inputs -------------------------------------------------------
    demands = np.zeros(n + 1)
    service = np.zeros(n + 1)
    demands[1:] = [o.demand for o in orders]
    service[1:] = [o.service_seconds for o in orders]

    earliest = latest = None
    if any(o.earliest_seconds is not None or o.latest_seconds is not None for o in orders):
        earliest = np.zeros(n + 1)
        latest = np.full(n + 1, np.inf)
        for k, o in enumerate(orders, start=1):
            if o.earliest_seconds is not None:
                earliest[k] = o.earliest_seconds
            if o.latest_seconds is not None:
                latest[k] = o.latest_seconds

    capacities = [v.capacity for v in request.vehicles]
    total_capacity = sum(capacities)
    total_demand = float(sum(o.demand for o in orders))
    fixed_fleet = total_demand <= total_capacity + 1e-9
    vehicles_by_capacity = sorted(request.vehicles, key=lambda v: -v.capacity)  # stable
    if fixed_fleet:
        capacity = max(capacities)
        route_capacities = [v.capacity for v in vehicles_by_capacity]
    else:
        capacity = min(capacities)  # every route must fit any van
        route_capacities = None
        warnings.append(
            f"Total demand ({total_demand:g}) exceeds total fleet capacity ({total_capacity:g}); "
            f"planning for the smallest vehicle ({capacity:g}) and marking surplus routes "
            f"{UNASSIGNED}."
        )

    shifts = [v.max_shift_seconds for v in request.vehicles if v.max_shift_seconds is not None]
    max_shift = min(shifts) if shifts else NO_SHIFT_LIMIT_SECONDS
    if shifts and (len(shifts) != len(request.vehicles) or len(set(shifts)) > 1):
        warnings.append(
            f"Vehicles have different shift limits; every route is planned for the shortest "
            f"({max_shift:g} s)."
        )

    # -- solve (CPU-bound: keep it off the event loop) ---------------------
    remaining = cfg.time_limit_seconds - (time.perf_counter() - t_request) - 0.05
    engine = SolverEngine(
        distance,
        duration,
        demands,
        service,
        capacity,
        max_shift,
        earliest_arrival=earliest,
        latest_arrival=latest,
        route_capacities=route_capacities,
        config=EngineConfig(
            time_budget_seconds=max(0.1, remaining),
            max_iterations=cfg.max_iterations,
            phase1=Phase1Config(seed=0),  # reproducible diversification
            mip=MipRepairConfig(a_param=cfg.a_param, time_limit_seconds=0.25),
            enforce_arbzg_breaks=cfg.enforce_arbzg_breaks,
        ),
    )
    t_solve = time.perf_counter()
    state = await asyncio.to_thread(engine.solve)
    solve_ms = (time.perf_counter() - t_solve) * 1000.0

    # -- map solver routes back to vehicles / order ids ----------------------
    route_loads = [state.route_load(r) for r in state.routes]
    active = [i for i, r in enumerate(state.routes) if len(r) > 2]

    assigned: list[tuple[str, int]] = []
    if fixed_fleet:
        # slot i of the fixed fleet IS vehicles_by_capacity[i]
        assigned = [(vehicles_by_capacity[i].id, i) for i in active]
    else:
        by_load = sorted(active, key=lambda i: -route_loads[i])
        for rank, route_idx in enumerate(by_load):
            vid = vehicles_by_capacity[rank].id if rank < len(vehicles_by_capacity) else UNASSIGNED
            assigned.append((vid, route_idx))
    order_of_vehicle = {v.id: i for i, v in enumerate(request.vehicles)}
    assigned.sort(key=lambda t: (order_of_vehicle.get(t[0], len(order_of_vehicle)), t[1]))

    routes_out: list[RouteOut] = []
    for vid, route_idx in assigned:
        route = state.routes[route_idx]
        shift_seconds, _ = state.route_duration_and_tw_violation(route)
        routes_out.append(
            RouteOut(
                vehicle_id=vid,
                stop_ids=[orders[c - 1].id for c in route[1:-1]],
                total_load=route_loads[route_idx],
                total_distance_km=state.route_distance(route) / 1000.0,
                total_duration_seconds=shift_seconds,
            )
        )

    # -- feasibility, honestly reported -----------------------------------
    feasible = state.is_feasible()
    if len(active) > len(request.vehicles):
        feasible = False
        warnings.append(
            f"The plan needs {len(active)} routes but only {len(request.vehicles)} "
            f"vehicle(s) were provided; extra routes are marked {UNASSIGNED}."
        )
    if state.true_capacity_excess() > 1e-6:
        if fixed_fleet:
            warnings.append(
                f"The orders cannot be packed into the vehicles: capacity exceeded by "
                f"{state.true_capacity_excess():g} unit(s) in total."
            )
        else:
            warnings.append(f"Capacity exceeded by {state.true_capacity_excess():g} unit(s) in total.")
    if state.total_time_window_violation > 1e-6:
        warnings.append(
            f"Time windows violated by {state.total_time_window_violation:.0f} s in total."
        )
    if state.total_duration_excess > 1e-6:
        warnings.append(
            f"Shift limit exceeded by {state.total_duration_excess:.0f} s in total "
            "(driving + service + waiting"
            + (" + mandatory break" if cfg.enforce_arbzg_breaks else "")
            + ")."
        )

    initial_km = engine.stats.initial_distance / 1000.0
    optimized_km = state.routing_distance_cost / 1000.0
    savings = 100.0 * (initial_km - optimized_km) / initial_km if initial_km > 0 else 0.0
    if not math.isfinite(savings):
        savings = 0.0

    return OptimizationResponse(
        feasible=feasible,
        initial_distance_km=initial_km,
        optimized_distance_km=optimized_km,
        savings_percent=savings,
        solve_time_ms=solve_ms,
        routes=routes_out,
        warnings=warnings,
    )
