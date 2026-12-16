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
- If total demand EXCEEDS total fleet capacity, a bounded partial-service
  planner uses the real per-vehicle capacities, shift limits and time windows.
  All unserved orders remain explicit; an UNASSIGNED placeholder route is
  retained for API compatibility but MUST NOT be dispatched.
- Fixed fleets and overflow service use each vehicle's actual shift limit.

Shift length = driving + service + idle waiting (+ the ArbZG break when
`solver_config.enforce_arbzg_breaks`), and it is OPTIMIZED: exceeding the limit is
penalized in the objective, not merely reported. The vehicle leaves the depot at
a configurable departure offset from a shared planning epoch; customer windows
remain relative to that epoch. Shift duration excludes the pre-departure interval.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from typing import Awaitable, Callable, Literal, Optional

import numpy as np
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services.osrm import MatrixResult, fetch_osrm_matrices_ex, fetch_route_geometry_ex
from app.services.geocoding import geocode_address, GeocodingError
from app.services.navigation import google_maps_leg_urls
from app.services.overflow import plan_heterogeneous_overflow
from app.services.solver_worker import (
    WorkerBusy, WorkerError, WorkerTimeout, isolated_enabled, run_isolated, worker_timings,
)
from app import db
from app.services.auth import Principal, principal
from app.services import entitlements, job_idempotency
from app.services.durable_jobs import DurableJobManager
from app.solver.engine import EngineConfig, SolverEngine, auto_duration_penalty_weight
from app.solver.local_search import Phase1Config
from app.solver.mip_repair import MipRepairConfig
from app.solver.state import best_route_departure, planned_break_intervals, route_schedule_details

router = APIRouter(prefix="/api/v1", tags=["optimization"], dependencies=[Depends(principal)])

MAX_ORDERS = 250
MAX_VEHICLES = 30
NO_SHIFT_LIMIT_SECONDS = 1.0e12
UNASSIGNED = "UNASSIGNED"

MatrixProvider = Callable[[list[tuple[float, float]], str], Awaitable[MatrixResult]]


def _validate_matrices(distance, duration, size):
    if distance.shape != (size, size) or duration.shape != (size, size):
        raise HTTPException(502, "matrix provider returned wrong-sized matrices")
    if not (np.all(np.isfinite(distance)) and np.all(np.isfinite(duration))):
        raise HTTPException(502, "matrix provider returned nonfinite entries")
    if np.any(distance < 0) or np.any(duration < 0):
        raise HTTPException(502, "matrix provider returned negative entries")


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------


class Depot(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    address: Optional[str] = None


class Vehicle(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    id: str = Field(min_length=1)
    capacity: float = Field(gt=0.0)
    max_shift_seconds: Optional[float] = Field(default=None, gt=0.0)


class Order(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    id: str = Field(min_length=1)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    demand: float = Field(ge=0.0)
    priority: int = Field(default=0, ge=0, le=100)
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
    model_config = ConfigDict(allow_inf_nan=False)
    max_iterations: int = Field(default=1500, ge=1, le=1_000_000)
    time_limit_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    """Soft matrix/solve budget; isolated mode enforces remaining active worker time.
    Worker startup, geometry, serialization and persistence are separate overhead.
    """
    a_param: Literal[1, 2] = 2
    """Phase 2 micro-surgery: max customers moved out of / into a route per round."""
    enforce_arbzg_breaks: bool = False
    """Opt into modeled timed working-time breaks, not a legal certification."""
    earliest_departure_seconds: float = Field(default=0.0, ge=0.0, le=86400.0)
    latest_departure_seconds: float = Field(default=0.0, ge=0.0, le=86400.0)

    @model_validator(mode="after")
    def _departure_window_is_ordered(self) -> "SolverConfigIn":
        if self.earliest_departure_seconds > self.latest_departure_seconds:
            raise ValueError("earliest_departure_seconds must not exceed latest_departure_seconds")
        return self


class OptimizationRequest(BaseModel):
    depot: Depot
    vehicles: list[Vehicle] = Field(min_length=1, max_length=MAX_VEHICLES)
    orders: list[Order] = Field(min_length=1, max_length=MAX_ORDERS)
    solver_config: SolverConfigIn = Field(default_factory=SolverConfigIn)
    scenario_name: Optional[str] = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def _semantic_checks(self) -> "OptimizationRequest":
        for label, items in (("vehicle", self.vehicles), ("order", self.orders)):
            ids = [item.id for item in items]
            if len(set(ids)) != len(ids):
                raise ValueError(f"duplicate {label} ids")
            if label == "vehicle" and UNASSIGNED in ids:
                raise ValueError("UNASSIGNED is a reserved vehicle identifier")
        biggest = max(v.capacity for v in self.vehicles)
        too_big = [o.id for o in self.orders if o.demand > biggest]
        if too_big:
            raise ValueError(
                f"order(s) {too_big[:5]} exceed the largest vehicle capacity ({biggest}) "
                "and can never be served"
            )
        return self


class StopDetail(BaseModel):
    id: str
    sequence: int
    lat: float
    lon: float
    demand: float
    service_seconds: float
    earliest_seconds: Optional[float] = None
    latest_seconds: Optional[float] = None
    arrival_seconds: float
    start_service_seconds: float
    wait_seconds: float
    departure_seconds: float
    late_seconds: float
    cumulative_load: float


class BreakEvent(BaseModel):
    start_seconds: float
    end_seconds: float
    duration_seconds: float


class RouteOut(BaseModel):
    vehicle_id: str
    stop_ids: list[str]
    dispatchable: bool = True
    total_load: float
    total_distance_km: float
    total_duration_seconds: float
    depot_departure_seconds: float = 0.0
    depot_return_seconds: Optional[float] = None
    stops_detail: list[StopDetail] = Field(default_factory=list)
    geometry: list[list[float]] = Field(default_factory=list)
    geometry_source: Literal['osrm', 'straight_line'] = 'straight_line'
    navigation_urls: list[str] = Field(default_factory=list)
    driving_seconds: float = 0.0
    service_seconds: float = 0.0
    waiting_seconds: float = 0.0
    break_seconds: float = 0.0
    """Modeled pause time, distinct from idle waiting."""
    break_events: list[BreakEvent] = Field(default_factory=list)
    break_events_truncated: bool = False


def _schedule_inputs(orders):
    """Convert order schema to solver arrays once per request."""
    service = np.zeros(len(orders) + 1)
    earliest = np.zeros(len(orders) + 1)
    latest = np.full(len(orders) + 1, np.inf)
    for node, order in enumerate(orders, 1):
        service[node] = order.service_seconds
        earliest[node] = order.earliest_seconds or 0.0
        if order.latest_seconds is not None:
            latest[node] = order.latest_seconds
    return service, earliest, latest


def _describe_route(vehicle_id, seq, orders, dm, tm, schedule_inputs, enforce, depot_departure=0.0):
    """Serialize the exact same scheduling kernel used by both solver phases."""
    service, earliest, latest = schedule_inputs
    work, shift, late_total, timeline = route_schedule_details(
        seq, tm, service, earliest, latest, enforce, depot_departure,
    )
    driving = sum(float(tm[a, b]) for a, b in zip(seq[:-1], seq[1:])) if len(seq) > 2 else 0.0
    distance = sum(float(dm[a, b]) for a, b in zip(seq[:-1], seq[1:])) if len(seq) > 2 else 0.0
    load = served = waited = 0.0
    details = []
    for pos, node in enumerate(seq[1:-1], 1):
        order = orders[node - 1]
        arrival, start, wait, stop_departure, late = map(float, timeline[pos - 1])
        load += order.demand
        served += order.service_seconds
        waited += wait
        details.append(StopDetail(
            id=order.id, sequence=pos, lat=order.lat, lon=order.lon,
            demand=order.demand, service_seconds=order.service_seconds,
            earliest_seconds=order.earliest_seconds, latest_seconds=order.latest_seconds,
            arrival_seconds=arrival, start_service_seconds=start, wait_seconds=wait,
            departure_seconds=stop_departure, late_seconds=late, cumulative_load=load,
        ))
    pause = max(0.0, shift - work)
    intervals, truncated = planned_break_intervals(pause)
    return RouteOut(
        vehicle_id=vehicle_id, stop_ids=[s.id for s in details],
        total_load=load, total_distance_km=distance / 1000.0,
        total_duration_seconds=shift, stops_detail=details,
        depot_departure_seconds=depot_departure, depot_return_seconds=depot_departure + shift,
        driving_seconds=driving, service_seconds=served, waiting_seconds=waited,
        break_seconds=pause, break_events=[
            BreakEvent(start_seconds=depot_departure+a, end_seconds=depot_departure+b, duration_seconds=b-a)
            for a, b in intervals
        ], break_events_truncated=truncated,
    ), late_total


BREAK_REVIEW_ADVISORY = (
    "Modeled breaks affect ETAs; verify safe stopping locations and service interruptions. "
    "Driving-time rules, daily/weekly rest and legal compliance are not validated."
)


def _append_break_warnings(routes, warnings):
    if any(route.break_events for route in routes):
        warnings.append(BREAK_REVIEW_ADVISORY)
    if any(route.break_events_truncated for route in routes):
        warnings.append("Break event list truncated; full shift and pause totals are retained.")


class UnassignedOrder(BaseModel):
    id: str
    demand: float
    priority: int = 0
    reason: Literal[
        "insufficient_remaining_capacity", "no_feasible_insertion_found",
        "time_budget_exhausted", "not_assigned_by_dispatcher"
    ]


class OptimizationPerformance(BaseModel):
    """Measured server pipeline, before persistence, transport and queue wait."""
    solver_mode: Literal["thread", "isolated"]
    matrix_ms: float = Field(ge=0)
    solver_wall_ms: float = Field(ge=0)
    worker_startup_ms: Optional[float] = Field(default=None, ge=0)
    worker_active_ms: Optional[float] = Field(default=None, ge=0)
    route_details_ms: float = Field(ge=0)
    geometry_ms: float = Field(ge=0)
    pipeline_ms: float = Field(ge=0)


class OptimizationResponse(BaseModel):
    feasible: bool
    initial_distance_km: float
    optimized_distance_km: float
    savings_percent: float
    solve_time_ms: float
    routes: list[RouteOut]
    unassigned_orders: list[UnassignedOrder] = Field(default_factory=list)
    served_orders_count: int = 0
    unassigned_orders_count: int = 0
    served_distance_km: float = 0.0
    served_routes_feasible: bool = True
    warnings: list[str] = Field(default_factory=list)
    matrix_source: str = "unknown"
    performance: Optional[OptimizationPerformance] = None
    geometry_source: Literal['osrm', 'straight_line'] = 'straight_line'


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


async def _execute_isolated(kind, args, kwargs, execution_seconds, timings=None):
    token = worker_timings.set(timings)
    try:
        return await run_isolated(
            kind, args, kwargs, execution_seconds=execution_seconds,
        )
    except WorkerTimeout as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except WorkerBusy as exc:
        raise HTTPException(status_code=503, detail=str(exc),
                            headers={"Retry-After": "1"}) from exc
    except WorkerError as exc:
        raise HTTPException(status_code=503, detail="Solver worker failed") from exc
    finally:
        worker_timings.reset(token)


@router.post("/optimize", response_model=OptimizationResponse)
async def optimize(
    request: OptimizationRequest,
    osrm_base_url: str = Depends(get_osrm_base_url),
    matrix_provider: MatrixProvider = Depends(get_matrix_provider),
    actor: Principal = Depends(principal),
) -> OptimizationResponse:
    await asyncio.to_thread(entitlements.reserve, actor.organization_id, len(request.orders), len(request.vehicles), 'optimization')
    return await _optimize(request, osrm_base_url, matrix_provider, organization_id=actor.organization_id)


async def _optimize(
    request: OptimizationRequest, osrm_base_url: str, matrix_provider: MatrixProvider,
    *, force_isolated: bool = False, persist: bool = True, organization_id=None,
) -> OptimizationResponse:
    t_request = time.perf_counter()
    cfg = request.solver_config
    orders = request.orders
    n = len(orders)
    warnings: list[str] = []

    # -- matrices: index 0 = depot, 1..N = orders, in request order -----------
    coordinates = [(request.depot.lon, request.depot.lat)] + [(o.lon, o.lat) for o in orders]
    matrices = await matrix_provider(coordinates, osrm_base_url)
    matrix_ms = (time.perf_counter() - t_request) * 1000
    duration, distance = matrices.duration_matrix, matrices.distance_matrix
    _validate_matrices(distance, duration, n + 1)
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
    overflow = total_demand > total_capacity + 1e-9
    vehicles_by_capacity = sorted(request.vehicles, key=lambda v: -v.capacity)  # stable
    slot_shifts = [
        v.max_shift_seconds if v.max_shift_seconds is not None else NO_SHIFT_LIMIT_SECONDS
        for v in vehicles_by_capacity
    ]
    t_solve = time.perf_counter()
    overflow_result = None
    timings = {}
    isolated = force_isolated or isolated_enabled()
    remaining = cfg.time_limit_seconds - (time.perf_counter() - t_request) - 0.05
    # Reserve active time for result serialization and worker exit. The
    # algorithm still receives a soft budget; the parent enforces the cap.
    worker_soft_budget = max(0.001, remaining * 0.8)
    if overflow:
        # Fixed real vehicle slots. Never optimize discarded orders as if
        # additional vehicles were available, and never fabricate an ETA.
        deadline = time.perf_counter() + max(
            0.05, cfg.time_limit_seconds - (time.perf_counter() - t_request) - 0.05
        )
        overflow_args = (
            distance, duration, demands, service, earliest, latest,
            [v.capacity for v in vehicles_by_capacity], slot_shifts,
            [o.priority for o in orders], cfg.enforce_arbzg_breaks,
            cfg.earliest_departure_seconds, cfg.latest_departure_seconds,
        )
        if isolated:
            overflow_result = await _execute_isolated(
                "overflow", overflow_args, {"budget_seconds": worker_soft_budget},
                remaining, timings,
            )
        else:
            overflow_result = await asyncio.to_thread(
                plan_heterogeneous_overflow, *overflow_args, deadline,
            )
        state = overflow_result.state
        warnings.append(
            f"Total demand ({total_demand:g}) exceeds total fleet capacity ({total_capacity:g}); "
            f"{len(overflow_result.unassigned)} order(s) are {UNASSIGNED}. "
            "The partial-service plan uses each vehicle's real capacity and shift limit."
        )
        if overflow_result.budget_exhausted:
            warnings.append(
                "Partial-service search exhausted its time budget; some orders were not evaluated."
            )
    else:
        shifts = [v.max_shift_seconds for v in request.vehicles if v.max_shift_seconds is not None]
        max_shift = min(shifts) if shifts else NO_SHIFT_LIMIT_SECONDS
        mixed_shifts = len(set(slot_shifts)) > 1
        fixed_args = (distance, duration, demands, service, max(capacities), max_shift)
        fixed_kwargs = dict(
            earliest_arrival=earliest, latest_arrival=latest,
            route_capacities=[v.capacity for v in vehicles_by_capacity],
            route_shift_limits=slot_shifts if mixed_shifts else None,
            departure_min=cfg.earliest_departure_seconds,
            departure_max=cfg.latest_departure_seconds,
            config=EngineConfig(
                time_budget_seconds=worker_soft_budget if isolated else max(0.1, remaining),
                max_iterations=cfg.max_iterations,
                phase1=Phase1Config(seed=0),
                mip=MipRepairConfig(a_param=cfg.a_param, time_limit_seconds=0.25),
                enforce_arbzg_breaks=cfg.enforce_arbzg_breaks,
            ),
        )
        if isolated:
            state, initial_distance = await _execute_isolated(
                "fixed", fixed_args, fixed_kwargs, remaining, timings,
            )
        else:
            engine = SolverEngine(*fixed_args, **fixed_kwargs)
            state = await asyncio.to_thread(engine.solve)
            initial_distance = engine.stats.initial_distance

    solve_ms = (time.perf_counter() - t_solve) * 1000.0
    t_details = time.perf_counter()
    route_loads = [state.route_load(r) for r in state.routes]
    active = [i for i, r in enumerate(state.routes) if len(r) > 2]
    assigned = [(vehicles_by_capacity[i].id, i) for i in active]
    order_of_vehicle = {v.id: i for i, v in enumerate(request.vehicles)}
    assigned.sort(key=lambda t: (order_of_vehicle.get(t[0], len(order_of_vehicle)), t[1]))

    routes_out: list[RouteOut] = []
    schedule_inputs = _schedule_inputs(orders)
    for vid, route_idx in assigned:
        out, _ = _describe_route(
            vid, state.routes[route_idx], orders, distance, duration,
            schedule_inputs, cfg.enforce_arbzg_breaks, state.route_departures[route_idx],
        )
        routes_out.append(out)
    unassigned_orders: list[UnassignedOrder] = []
    if overflow_result is not None and overflow_result.unassigned:
        unassigned_orders = [
            UnassignedOrder(
                id=orders[node - 1].id,
                demand=orders[node - 1].demand,
                priority=orders[node - 1].priority,
                reason=overflow_result.reasons[node],
            )
            for node in overflow_result.unassigned
        ]
        # Legacy clients expect every order in the routes array. This is
        # NOT a dispatchable tour, and its time/distance is not operational.
        placeholder, _ = _describe_route(
            UNASSIGNED, [0, *overflow_result.unassigned, 0], orders,
            distance, duration, schedule_inputs, cfg.enforce_arbzg_breaks,
            cfg.earliest_departure_seconds,
        )
        placeholder.dispatchable = False
        placeholder.break_events = []
        routes_out.append(placeholder)
    _append_break_warnings([r for r in routes_out if r.dispatchable], warnings)

    # Fetch display geometry separately from the solver and its matrices.
    # Avoid holding up the response on an unreachable OSRM for every vehicle.
    async def add_geometry(out: RouteOut) -> None:
        if not out.dispatchable:
            # Unassigned stops have no delivery route / navigation link.
            return
        coords = [(request.depot.lon, request.depot.lat)]
        coords.extend((s.lon, s.lat) for s in out.stops_detail)
        coords.append((request.depot.lon, request.depot.lat))
        out.geometry, out.geometry_source = await fetch_route_geometry_ex(
            coords, osrm_base_url if matrices.source == 'osrm' else ''
        )
        out.navigation_urls = google_maps_leg_urls(
            (request.depot.lat, request.depot.lon),
            [(s.lat, s.lon) for s in out.stops_detail],
        )

    t_geometry = time.perf_counter()
    await asyncio.gather(*(add_geometry(out) for out in routes_out))
    geometry_ms = (time.perf_counter() - t_geometry) * 1000
    details_ms = (t_geometry - t_details) * 1000

    # -- feasibility, honestly reported -----------------------------------
    served_routes_feasible = state.is_feasible()
    feasible = served_routes_feasible and not unassigned_orders
    if state.true_capacity_excess() > 1e-6:
        warnings.append(
            f"The orders cannot be packed into the vehicles: capacity exceeded by "
            f"{state.true_capacity_excess():g} unit(s) in total."
        )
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

    served_km = state.routing_distance_cost / 1000.0
    if overflow_result is not None:
        # Compatibility contract: optimized_distance includes the non-driving
        # UNASSIGNED placeholder's hypothetical distance. Do not use this KPI
        # for operational cost or savings estimates. Use served_distance_km.
        optimized_km = sum(r.total_distance_km for r in routes_out)
        initial_km = optimized_km
    else:
        initial_km = initial_distance / 1000.0
        optimized_km = served_km
    savings = 100.0 * (initial_km - optimized_km) / initial_km if initial_km > 0 else 0.0
    if not math.isfinite(savings):
        savings = 0.0

    response = OptimizationResponse(
        feasible=feasible,
        initial_distance_km=initial_km,
        optimized_distance_km=optimized_km,
        savings_percent=savings,
        solve_time_ms=solve_ms,
        routes=routes_out,
        unassigned_orders=unassigned_orders,
        served_orders_count=sum(len(r.stop_ids) for r in routes_out if r.dispatchable),
        unassigned_orders_count=len(unassigned_orders),
        served_distance_km=served_km,
        served_routes_feasible=served_routes_feasible,
        warnings=warnings,
        matrix_source=matrices.source,
        geometry_source=('osrm' if active and all(r.geometry_source == 'osrm' for r in routes_out if r.dispatchable) else 'straight_line'),
    )
    response.performance = OptimizationPerformance(
        solver_mode='isolated' if isolated else 'thread',
        matrix_ms=matrix_ms, solver_wall_ms=solve_ms,
        route_details_ms=details_ms, geometry_ms=geometry_ms,
        pipeline_ms=(time.perf_counter()-t_request)*1000, **timings,
    )
    # Persist successful calculations with full request/response snapshots.
    # SQLite I/O runs off the async event loop and is isolated from the solver.
    if persist:
        await _persist_optimization(request, response.model_dump(mode="json"), organization_id)
    return response


async def _persist_optimization(request, result, organization_id=None):
    await asyncio.to_thread(
        db.add_run,
        request.scenario_name or request.depot.address or "Daily plan",
        request.model_dump(mode="json"),
        result, organization_id=organization_id,
    )


def _job_manager(http_request: Request):
    manager = getattr(http_request.app.state, "optimization_jobs", None)
    if manager is None or not isolated_enabled():
        raise HTTPException(503, "Optimization jobs require isolated worker mode")
    return manager


@router.post("/optimization-jobs", status_code=202)
async def submit_optimization_job(
    request: OptimizationRequest, http_request: Request,
    osrm_base_url: str = Depends(get_osrm_base_url),
    matrix_provider: MatrixProvider = Depends(get_matrix_provider),
    actor: Principal = Depends(principal),
    idempotency_key: Optional[str] = Header(default=None, alias=job_idempotency.HEADER),
):
    """Queue one optimization job.

    Optional Idempotency-Key (Sprint 22A): a repeat with the same key and the
    same normalized request returns the original job (header
    Idempotent-Replayed: true) without another job, charge or history entry.
    A different request returns 409; a pruned original job returns 410.
    """
    manager = _job_manager(http_request)
    key = job_idempotency.validate(idempotency_key)
    payload = request.model_dump(mode='json')
    request_hash = job_idempotency.fingerprint(payload) if key is not None else None
    usage = (len(request.orders), len(request.vehicles))

    if isinstance(manager, DurableJobManager):
        # Charge, key and admission commit in one journal transaction.
        snapshot, replayed = await manager.submit_request(
            actor.organization_id, payload, request_key=key, request_hash=request_hash, usage=usage)
    else:
        async def execute():
            result = await _optimize(
                request, osrm_base_url, matrix_provider,
                force_isolated=True, persist=False, organization_id=actor.organization_id,
            )
            return result.model_dump(mode="json")

        async def persist_result(result):
            await _persist_optimization(request, result, actor.organization_id)

        async def charge():
            await asyncio.to_thread(entitlements.reserve, actor.organization_id, *usage, 'optimization')

        snapshot, replayed = await manager.submit_request(
            execute, persist_result, organization_id=actor.organization_id,
            request_key=key, request_hash=request_hash, charge=charge)
    if replayed:
        return JSONResponse(snapshot, status_code=202, headers={"Idempotent-Replayed": "true"})
    return snapshot


@router.get("/optimization-jobs")
async def list_optimization_jobs(http_request: Request, actor: Principal = Depends(principal)):
    manager = _job_manager(http_request)
    if isinstance(manager, DurableJobManager):
        return await manager.list(actor.organization_id)
    return [{key: value for key, value in job.snapshot().items() if key != "result"}
            for job in reversed(list(manager.jobs.values())) if job.organization_id == actor.organization_id]


@router.get("/optimization-jobs/{job_id}")
async def get_optimization_job(job_id: str, http_request: Request, actor: Principal = Depends(principal)):
    manager = _job_manager(http_request)
    if isinstance(manager, DurableJobManager):
        return await manager.get(job_id, actor.organization_id)
    return manager.get(job_id, actor.organization_id).snapshot()


@router.delete("/optimization-jobs/{job_id}")
async def cancel_optimization_job(job_id: str, http_request: Request, actor: Principal = Depends(principal)):
    manager = _job_manager(http_request)
    if isinstance(manager, DurableJobManager):
        return await manager.cancel(job_id, actor.organization_id)
    return manager.cancel(job_id, actor.organization_id).snapshot()


@router.get("/subscription")
def subscription(actor: Principal = Depends(principal)):
    return entitlements.overview(actor.organization_id)


@router.get("/auth/me")
def auth_me(actor: Principal = Depends(principal)):
    return {"organization_id": actor.organization_id, "account_id": actor.account_id, "role": actor.role}


@router.get("/demo-scenario", response_model=OptimizationRequest)
def demo_scenario() -> OptimizationRequest:
    """Deterministic illustrative Munich bakery/gastro route planning dataset."""
    districts = [
        ("Schwabing", 48.1624, 11.5864), ("Maxvorstadt", 48.1503, 11.5666),
        ("Haidhausen", 48.1322, 11.6030), ("Sendling", 48.1181, 11.5439),
        ("Bogenhausen", 48.1500, 11.6192), ("Neuhausen", 48.1531, 11.5322),
        ("Pasing", 48.1464, 11.4621), ("Giesing", 48.1123, 11.5920),
        ("Laim", 48.1391, 11.5014), ("Lehel", 48.1403, 11.5976),
        ("Westend", 48.1350, 11.5396), ("Au", 48.1244, 11.5951),
    ]
    types = ["CAFE", "BISTRO", "HOTEL", "RESTAURANT", "GASTRO"]
    orders = []
    for i in range(60):
        name, lat, lon = districts[i % len(districts)]
        band = i // len(districts)
        # Grid-like offsets create reproducible distinct stops within each district.
        lat += (band - 2) * 0.0017 + ((i * 7) % 3 - 1) * 0.00035
        lon += (band - 2) * 0.0021 + ((i * 11) % 3 - 1) * 0.0004
        orders.append(Order(
            id=f"{types[i % len(types)]}-{name}-{i + 1:02d}",
            lat=round(lat, 6), lon=round(lon, 6),
            demand=float(5 + i % 4), service_seconds=float(180 + (i % 5) * 60),
            earliest_seconds=0.0, latest_seconds=21600.0,
        ))
    return OptimizationRequest(
        depot=Depot(lat=48.1351, lon=11.5820,
                    address="Großmarkthalle München, Schäftlarnstraße 10, 81371 München"),
        vehicles=[
            Vehicle(id="VAN-SPRINTER-1", capacity=140, max_shift_seconds=28800),
            Vehicle(id="VAN-SPRINTER-2", capacity=140, max_shift_seconds=28800),
            Vehicle(id="VAN-CADDY-1", capacity=85, max_shift_seconds=28800),
            Vehicle(id="VAN-CADDY-2", capacity=85, max_shift_seconds=28800),
        ], orders=orders,
        solver_config=SolverConfigIn(max_iterations=1500, time_limit_seconds=3.5,
                                     a_param=2, enforce_arbzg_breaks=True),
    )


# --------------------------------------------------------------------------
# CSV address resolution. Clients supply parsed rows, not raw file uploads.
# --------------------------------------------------------------------------

class GeocodeOrderIn(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    id: str = Field(min_length=1)
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lon: Optional[float] = Field(default=None, ge=-180, le=180)
    address: Optional[str] = None
    postal_code: Optional[str] = None
    city: Optional[str] = None
    country: str = "Germany"
    priority: int = Field(default=0, ge=0, le=100)
    demand: float = Field(ge=0)
    service_seconds: float = Field(default=0, ge=0)
    earliest_seconds: Optional[float] = Field(default=None, ge=0)
    latest_seconds: Optional[float] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_location(self) -> "GeocodeOrderIn":
        if (self.lat is None) != (self.lon is None):
            raise ValueError("lat and lon must be provided together")
        if self.lat is None and not all((self.address, self.postal_code, self.city)):
            raise ValueError("provide lat/lon or address, postal_code and city")
        if (self.earliest_seconds is not None and self.latest_seconds is not None
                and self.earliest_seconds > self.latest_seconds):
            raise ValueError("earliest_seconds cannot exceed latest_seconds")
        return self


class GeocodeOrdersRequest(BaseModel):
    orders: list[GeocodeOrderIn] = Field(min_length=1, max_length=MAX_ORDERS)

    @model_validator(mode="after")
    def ids_unique(self) -> "GeocodeOrdersRequest":
        ids = [order.id for order in self.orders]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate order ids")
        return self


class GeocodeOrdersResponse(BaseModel):
    orders: list[Order]


@router.post("/geocode-orders", response_model=GeocodeOrdersResponse)
async def geocode_orders(request: GeocodeOrdersRequest) -> GeocodeOrdersResponse:
    """Resolve address CSV entries outside the solver; never guess missing points."""
    resolved = []
    for item in request.orders:
        if item.lat is not None and item.lon is not None:
            lat, lon = item.lat, item.lon
        else:
            try:
                lat, lon = await geocode_address(
                    item.address or "", item.postal_code or "", item.city or "",
                    item.country,
                )
            except GeocodingError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"order {item.id}: {exc}",
                ) from exc
        resolved.append(Order(
            id=item.id, lat=lat, lon=lon, demand=item.demand, priority=item.priority,
            service_seconds=item.service_seconds,
            earliest_seconds=item.earliest_seconds,
            latest_seconds=item.latest_seconds,
        ))
    return GeocodeOrdersResponse(orders=resolved)

# --------------------------------------------------------------------------
# Manual route evaluation uses OSRM matrices, NOT coordinate approximations
# inside the solver. Break calculation reuses the solver's canonical helper.
# --------------------------------------------------------------------------

class ProposedRoute(BaseModel):
    vehicle_id: str
    stop_ids: list[str] = Field(default_factory=list)


class EvaluateRoutesRequest(BaseModel):
    scenario: OptimizationRequest
    routes: list[ProposedRoute] = Field(min_length=1, max_length=MAX_VEHICLES + 1)


@router.post("/evaluate-routes", response_model=OptimizationResponse)
async def evaluate_routes(
    request: EvaluateRoutesRequest,
    osrm_base_url: str = Depends(get_osrm_base_url),
    matrix_provider: MatrixProvider = Depends(get_matrix_provider),
    actor: Principal = Depends(principal),
) -> OptimizationResponse:
    """Recompute every edited tour from the same asymmetric matrix semantics.

    This evaluates a dispatcher-proposed plan without re-optimizing its stop
    sequence. Break-aware ETAs use the same timeline as optimization.
    """

    start_time = time.perf_counter()
    scenario = request.scenario
    orders = {o.id: o for o in scenario.orders}
    vehicles = {v.id: v for v in scenario.vehicles}
    route_ids = [r.vehicle_id for r in request.routes]
    if len(route_ids) != len(set(route_ids)):
        raise HTTPException(422, "duplicate route vehicle IDs")
    if any(vid not in vehicles and vid != UNASSIGNED for vid in route_ids):
        raise HTTPException(422, "unknown route vehicle ID")
    flattened = [oid for route in request.routes for oid in route.stop_ids]
    if len(flattened) != len(set(flattened)):
        raise HTTPException(422, "duplicate order assignment")
    if set(flattened) != set(orders):
        raise HTTPException(422, "every order must be assigned exactly once")
    await asyncio.to_thread(entitlements.reserve, actor.organization_id, len(scenario.orders), len(scenario.vehicles), 'evaluation')
    ordered = list(scenario.orders)
    positions = {o.id: index + 1 for index, o in enumerate(ordered)}
    coords = [(scenario.depot.lon, scenario.depot.lat)] + [(o.lon, o.lat) for o in ordered]
    matrices = await matrix_provider(coords, osrm_base_url)
    dm, tm = matrices.distance_matrix, matrices.duration_matrix
    n = len(ordered) + 1
    _validate_matrices(dm, tm, n)
    warnings: list[str] = []
    if matrices.source == "fallback":
        warnings.append("Road distances are offline estimates; OSRM unavailable.")
    elif matrices.note:
        warnings.append(matrices.note)
    routes: list[RouteOut] = []
    schedule_inputs = _schedule_inputs(ordered)
    duration_weight = auto_duration_penalty_weight(dm, tm)
    cfg = scenario.solver_config
    feasible = True
    assigned_feasible = True
    unassigned_orders: list[UnassignedOrder] = []
    for proposed in request.routes:
        if not proposed.stop_ids:
            continue
        seq = [0] + [positions[oid] for oid in proposed.stop_ids] + [0]
        if proposed.vehicle_id == UNASSIGNED:
            placeholder, _ = _describe_route(
                UNASSIGNED, seq, ordered, dm, tm, schedule_inputs,
                cfg.enforce_arbzg_breaks, cfg.earliest_departure_seconds,
            )
            placeholder.dispatchable = False
            placeholder.break_events = []
            routes.append(placeholder)
            unassigned_orders.extend(
                UnassignedOrder(
                    id=oid, demand=orders[oid].demand, priority=orders[oid].priority,
                    reason="not_assigned_by_dispatcher",
                ) for oid in proposed.stop_ids
            )
            feasible = False
            continue
        vehicle = vehicles[proposed.vehicle_id]
        departure = best_route_departure(
            seq, tm, *schedule_inputs, cfg.enforce_arbzg_breaks,
            cfg.earliest_departure_seconds, cfg.latest_departure_seconds,
            vehicle.max_shift_seconds or NO_SHIFT_LIMIT_SECONDS, 50.0, duration_weight,
        )
        out, late_total = _describe_route(
            vehicle.id, seq, ordered, dm, tm, schedule_inputs,
            cfg.enforce_arbzg_breaks, departure,
        )
        load = out.total_load
        shift = out.total_duration_seconds
        if load > vehicle.capacity + 1e-8:
            feasible = False
            assigned_feasible = False
            warnings.append(f"{vehicle.id}: load {load:g} exceeds capacity {vehicle.capacity:g}")
        if vehicle.max_shift_seconds is not None and shift > vehicle.max_shift_seconds + 1e-8:
            feasible = False
            assigned_feasible = False
            warnings.append(f"{vehicle.id}: shift duration exceeds limit")
        if late_total > 1e-8:
            feasible = False
            assigned_feasible = False
            warnings.append(f"{vehicle.id}: time windows violated by {late_total:.0f} s")
        route_coords = [(scenario.depot.lon, scenario.depot.lat)] + [
            (orders[oid].lon, orders[oid].lat) for oid in proposed.stop_ids
        ] + [(scenario.depot.lon, scenario.depot.lat)]
        geometry, source = await fetch_route_geometry_ex(
            route_coords, osrm_base_url if matrices.source == "osrm" else ""
        )
        out.geometry = geometry
        out.geometry_source = source
        out.navigation_urls = google_maps_leg_urls(
            (scenario.depot.lat, scenario.depot.lon),
            [(orders[oid].lat, orders[oid].lon) for oid in proposed.stop_ids],
        )
        routes.append(out)
    _append_break_warnings([r for r in routes if r.dispatchable], warnings)
    if unassigned_orders:
        warnings.append(
            f"{len(unassigned_orders)} order(s) remain {UNASSIGNED}; "
            "the placeholder must not be dispatched."
        )
    total_km = sum(r.total_distance_km for r in routes)
    served_km = sum(r.total_distance_km for r in routes if r.dispatchable)
    return OptimizationResponse(
        feasible=feasible,
        initial_distance_km=total_km,
        optimized_distance_km=total_km,
        savings_percent=0,
        solve_time_ms=(time.perf_counter() - start_time) * 1000,
        routes=routes,
        unassigned_orders=unassigned_orders,
        served_orders_count=sum(len(r.stop_ids) for r in routes if r.dispatchable),
        unassigned_orders_count=len(unassigned_orders),
        served_distance_km=served_km,
        served_routes_feasible=assigned_feasible,
        warnings=warnings,
        matrix_source=matrices.source,
        geometry_source="osrm" if any(r.dispatchable for r in routes) and all(r.geometry_source == "osrm" for r in routes if r.dispatchable) else "straight_line",
    )


# --------------------------------------------------------------------------
# Single-installation fleet profiles and recent plan history
# --------------------------------------------------------------------------


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    depot: Depot
    vehicles: list[Vehicle] = Field(min_length=1, max_length=MAX_VEHICLES)
    solver_config: SolverConfigIn = Field(default_factory=SolverConfigIn)

    @model_validator(mode="after")
    def clean_name_and_ids(self) -> "ProfileCreate":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("profile name cannot be blank")
        ids = [vehicle.id for vehicle in self.vehicles]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate vehicle IDs")
        return self


class ProfileOut(ProfileCreate):
    id: int
    created_at: str


class RunSummary(BaseModel):
    id: int
    created_at: str
    scenario_name: str
    order_count: int
    initial_distance_km: float
    optimized_distance_km: float
    savings_percent: float
    feasible: bool


class RunDetail(RunSummary):
    request: OptimizationRequest
    response: OptimizationResponse


@router.get("/profiles", response_model=list[ProfileOut])
def get_profiles(actor: Principal = Depends(principal)) -> list[dict]:
    return db.list_profiles(actor.organization_id)


@router.post("/profiles", response_model=ProfileOut, status_code=status.HTTP_201_CREATED)
def post_profile(profile: ProfileCreate, actor: Principal = Depends(principal)) -> dict:
    return db.add_profile(
        profile.name, profile.depot.model_dump(mode="json"),
        [vehicle.model_dump(mode="json") for vehicle in profile.vehicles],
        profile.solver_config.model_dump(mode="json"), organization_id=actor.organization_id,
    )


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_profile(profile_id: int, actor: Principal = Depends(principal)) -> None:
    if profile_id < 1 or not db.remove_profile(profile_id, actor.organization_id):
        raise HTTPException(status_code=404, detail="profile not found")


@router.get("/runs", response_model=list[RunSummary])
def get_runs(actor: Principal = Depends(principal)) -> list[dict]:
    return db.list_runs(actor.organization_id)


@router.get("/runs/{run_id}", response_model=RunDetail)
def get_run(run_id: int, actor: Principal = Depends(principal)) -> dict:
    if run_id < 1 or (run := db.get_run(run_id, actor.organization_id)) is None:
        raise HTTPException(status_code=404, detail="run not found")
    return run
