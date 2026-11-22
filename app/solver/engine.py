"""
Main solver loop for the VRP engine.

Coordinates:
  Phase 1  (app/solver/local_search.py): feasible <-> infeasible oscillating
           local search, which relaxes capacity by `gamma` while in its
           infeasible phase and so can hand back an overloaded solution.
  Phase 2  (app/solver/mip_repair.py): HiGHS micro-surgery that restores
           capacity feasibility. Run each time Phase 1 *exits* its infeasible
           phase.

Rules (see CLAUDE.md):
- This is the only module that orchestrates Phase 1 <-> Phase 2;
  local_search.py and mip_repair.py never call each other.
- Takes pre-computed `distance_matrix` / `duration_matrix` (from
  app/services/osrm.py) -- never computes distances itself.

Time budget: `time_budget_seconds` (default 5.0, for web-API
responsiveness) bounds the whole `solve()`. Neighborhood scans poll the
deadline between Python calls; a single in-flight Numba neighborhood scan,
construction or repair setup is NOT preemptible. A requested solve budget is
therefore a soft target, not a guaranteed hard wall timeout. The loop stops
early to reserve time for finalization, and EngineStats records overruns.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional, Sequence

import numpy as np

from app.solver.local_search import Phase1Config, Phase1Oscillator
from app.solver.mip_repair import (
    MipRepairConfig,
    MipRepairResult,
    restore_capacity_feasibility,
)
from app.solver.state import SolverState

_TOL = 1e-6


@dataclass
class EngineConfig:
    time_budget_seconds: float = 5.0
    """Wall-clock budget for the whole `solve()`."""

    initial_method: str = "savings"
    """Initial solution: "savings" (Clarke-Wright) or "nearest_neighbor"."""

    max_iterations: int = 1_000_000
    phase1: Phase1Config = field(default_factory=Phase1Config)

    mip: MipRepairConfig = field(
        default_factory=lambda: MipRepairConfig(time_limit_seconds=0.25)
    )
    """Phase 2 settings. Per-round HiGHS limit is 0.25 s here (vs the 50 ms
    standalone default): inside a multi-second solve a little more time lets
    HiGHS improve on its warm start."""

    min_repair_seconds: float = 0.005
    """Skip a Phase 2 call if less than this much budget remains."""

    enforce_arbzg_breaks: bool = False
    """German Working Hours Act: add a 30 min break to routes with more than 6 h
    of work and a 45 min total break above 9 h (see `app.solver.state`). Off by
    default."""

    repair_initial: bool = True
    """Run Phase 2 on the constructed solution if it starts capacity-infeasible
    (e.g. forced merges to fit a fixed fleet), so Phase 1 and `initial_distance`
    start from a capacity-feasible plan whenever one can be reached."""


@dataclass
class EngineStats:
    iterations: int = 0
    infeasible_phase_exits: int = 0
    repair_calls: int = 0
    repairs_restored_feasibility: int = 0
    repair_seconds: float = 0.0
    repair_precompute_seconds: float = 0.0
    repair_model_seconds: float = 0.0
    repair_highs_setup_seconds: float = 0.0
    repair_warm_start_seconds: float = 0.0
    repair_solver_seconds: float = 0.0
    repair_postprocess_seconds: float = 0.0
    elapsed_seconds: float = 0.0
    construction_seconds: float = 0.0
    initial_repair_seconds: float = 0.0
    oscillator_setup_seconds: float = 0.0
    phase1_seconds: float = 0.0
    phase1_step_seconds: float = 0.0
    longest_phase1_step_seconds: float = 0.0
    phase1_steps_crossing_deadline: int = 0
    finalization_seconds: float = 0.0
    budget_overrun_seconds: float = 0.0
    construction_exceeded_loop_deadline: bool = False
    """Observational phase timings; no solver work is interrupted for profiling."""
    best_cost: float = math.inf
    initial_distance: float = math.inf
    """Routing distance (m) of the constructed starting solution."""
    initial_feasible: bool = False
    initial_repaired: bool = False
    """Phase 2 was needed (and run) on the constructed solution."""
    duration_penalty_weight: float = 0.0
    """Shift-excess penalty per second actually used."""
    penalty_weight: float = 0.0
    """Capacity penalty actually used (see `auto_penalty_weight`)."""
    feasible: bool = False
    stopped_by: str = ""
    """"time_budget" or "max_iterations"."""
    last_repair: Optional[MipRepairResult] = None


def auto_penalty_weight(distance_matrix: np.ndarray, demands: np.ndarray) -> float:
    """Capacity penalty per unit of excess, scaled to the instance.

    Uses max_distance / max_demand (the initial-penalty rule of HGS-style
    solvers). A fixed weight is wrong on some scale: too weak and the
    steepest-descent scan rationally trades capacity excess for distance and
    the "feasible" phase drifts out of feasibility; the right value depends on
    the distance unit (metres here) and demand unit."""
    max_demand = float(np.max(demands)) if np.size(demands) else 0.0
    max_dist = float(np.max(distance_matrix)) if np.size(distance_matrix) else 0.0
    if max_demand <= 0.0 or max_dist <= 0.0:
        return 100.0
    return float(min(max(max_dist / max_demand, 1.0), 1.0e7))


def auto_duration_penalty_weight(distance_matrix: np.ndarray, duration_matrix: np.ndarray) -> float:
    """Shift-excess penalty per second, scaled to the instance.

    Five times the instance's characteristic speed (max_distance / max_duration,
    metres per second): one second of overtime costs as much as five seconds of
    driving, so overtime is strongly avoided yet still tradeable against a long
    detour. For urban speeds (~10 m/s) this is ~50, the same order as the
    time-window penalty."""
    max_dist = float(np.max(distance_matrix)) if np.size(distance_matrix) else 0.0
    max_dur = float(np.max(duration_matrix)) if np.size(duration_matrix) else 0.0
    if max_dist <= 0.0 or max_dur <= 0.0:
        return 50.0
    return float(min(max(5.0 * max_dist / max_dur, 1.0), 1.0e6))


class SolverEngine:
    """Orchestrates Phase 1 local search and Phase 2 MIP repair."""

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
        time_budget_seconds: Optional[float] = None,
        config: Optional[EngineConfig] = None,
        penalty_weight: Optional[float] = None,
        tw_penalty_weight: float = 50.0,
        duration_penalty_weight: Optional[float] = None,
        route_capacities: Optional[Sequence[float]] = None,
        route_shift_limits: Optional[Sequence[float]] = None,
        departure_min: float = 0.0,
        departure_max: float = 0.0,
    ) -> None:
        """`penalty_weight` / `duration_penalty_weight` = None (default) scale
        the capacity / shift-excess penalties to the instance
        (`auto_penalty_weight`, `auto_duration_penalty_weight`); pass numbers to
        override.

        `route_capacities` (one entry per vehicle) switches to FIXED-FLEET mode:
        at most that many routes, each on a vehicle with its own capacity
        (larger vehicles take heavier routes). Without it any number of routes of
        capacity `vehicle_capacity` is allowed. With more vehicles than customers
        only the largest `n` vehicles are retained in uniform-shift mode.
        Explicit `route_shift_limits` preserve every capacity/shift pair."""
        self.config = config or EngineConfig()
        if time_budget_seconds is not None:
            self.config.time_budget_seconds = float(time_budget_seconds)

        self._matrices = (distance_matrix, duration_matrix)
        self._demands = demands
        self._service_times = service_times
        self._vehicle_capacity = vehicle_capacity
        self._max_shift_duration = max_shift_duration
        self._departure_min = departure_min
        self._departure_max = departure_max
        self._earliest = earliest_arrival
        self._latest = latest_arrival
        self._penalty_weight = (
            float(penalty_weight)
            if penalty_weight is not None
            else auto_penalty_weight(np.asarray(distance_matrix), np.asarray(demands))
        )
        self._tw_penalty_weight = tw_penalty_weight
        self._duration_penalty_weight = (
            float(duration_penalty_weight)
            if duration_penalty_weight is not None
            else auto_duration_penalty_weight(np.asarray(distance_matrix), np.asarray(duration_matrix))
        )
        n_customers = len(np.asarray(demands)) - 1
        self._route_shift_limits = None
        if route_shift_limits is not None:
            if route_capacities is None or len(route_shift_limits) != len(route_capacities):
                raise ValueError("route_shift_limits require one entry per fixed-fleet vehicle")
            # Do not truncate to the largest n vehicles: smaller vans may have longer shifts.
            order = sorted(range(len(route_capacities)), key=lambda i: -float(route_capacities[i]))
            self._route_capacities = [float(route_capacities[i]) for i in order]
            self._route_shift_limits = [float(route_shift_limits[i]) for i in order]
        else:
            self._route_capacities = (
                sorted((float(c) for c in route_capacities), reverse=True)[: max(n_customers, 1)]
                if route_capacities is not None else None
            )

        self.stats = EngineStats()

    # ------------------------------------------------------------------

    def _build_state(self) -> SolverState:
        state = SolverState(
            self._matrices[0],
            self._matrices[1],
            self._demands,
            self._service_times,
            self._vehicle_capacity,
            self._max_shift_duration,
            earliest_arrival=self._earliest,
            latest_arrival=self._latest,
            penalty_weight=self._penalty_weight,
            tw_penalty_weight=self._tw_penalty_weight,
            duration_penalty_weight=self._duration_penalty_weight,
            route_capacities=self._route_capacities,
            route_shift_limits=self._route_shift_limits,
            departure_min=self._departure_min, departure_max=self._departure_max,
            enforce_arbzg_breaks=self.config.enforce_arbzg_breaks,
        )
        return state.build_initial_solution(self.config.initial_method)

    def _record_repair_timings(self, result: MipRepairResult) -> None:
        """Aggregate measured sub-stage times, preserving existing totals."""
        self.stats.repair_precompute_seconds += result.precompute_seconds
        self.stats.repair_model_seconds += result.model_seconds
        self.stats.repair_highs_setup_seconds += result.highs_setup_seconds
        self.stats.repair_warm_start_seconds += result.warm_start_seconds
        self.stats.repair_solver_seconds += result.solve_seconds
        self.stats.repair_postprocess_seconds += result.postprocess_seconds

    def run_phase2(
        self, osc: Phase1Oscillator, deadline: float
    ) -> Optional[MipRepairResult]:
        """Phase 2: restore capacity feasibility on the oscillator's current
        state, then re-synchronise Phase 1 with the edited state.

        Returns None if nothing needed repairing or no budget was left.
        """
        state = osc.state
        remaining = deadline - time.perf_counter()
        if remaining < self.config.min_repair_seconds:
            return None
        state.capacity_relaxation_gamma = 1.0
        state.evaluate()
        if state.true_capacity_excess() <= _TOL:
            return None

        result = restore_capacity_feasibility(
            state, self.config.mip, time_budget_seconds=remaining
        )
        self.stats.repair_calls += 1
        self.stats.repair_seconds += result.total_seconds
        self._record_repair_timings(result)
        self.stats.repairs_restored_feasibility += int(result.capacity_feasible)
        self.stats.last_repair = result

        osc.sync_after_external_change()
        return result

    def solve(self) -> SolverState:
        """Run Phase 1 with Phase 2 on every infeasible-phase exit, and
        return the best truly feasible solution found.

        If no feasible solution was ever found (e.g. the instance is
        infeasible), returns the current state after a best-effort repair;
        check `engine.stats.feasible`.
        """
        cfg = self.config
        t0 = time.perf_counter()
        hard_deadline = t0 + cfg.time_budget_seconds
        reserve = min(cfg.mip.time_limit_seconds + 0.01, 0.2 * cfg.time_budget_seconds)
        loop_deadline = hard_deadline - reserve

        self.stats = EngineStats()
        t_build = time.perf_counter()
        state = self._build_state()
        t_built = time.perf_counter()
        self.stats.construction_seconds = t_built - t_build
        self.stats.construction_exceeded_loop_deadline = t_built >= loop_deadline
        if cfg.repair_initial and state.true_capacity_excess() > _TOL:
            # e.g. a fixed-fleet construction that had to merge routes past a
            # vehicle's capacity: repair it before Phase 1 starts.
            budget = max(0.0, loop_deadline - time.perf_counter())
            t_initial_repair = time.perf_counter()
            repair = restore_capacity_feasibility(
                state, cfg.mip, time_budget_seconds=min(budget, 0.4 * cfg.time_budget_seconds)
            )
            self.stats.initial_repair_seconds = time.perf_counter() - t_initial_repair
            self.stats.initial_repaired = True
            self.stats.repair_calls += 1
            self.stats.repair_seconds += repair.total_seconds
            self._record_repair_timings(repair)
            self.stats.repairs_restored_feasibility += int(repair.capacity_feasible)
            self.stats.last_repair = repair
        self.stats.initial_distance = state.routing_distance_cost
        self.stats.initial_feasible = state.is_feasible()
        self.stats.penalty_weight = self._penalty_weight
        self.stats.duration_penalty_weight = self._duration_penalty_weight
        t_osc = time.perf_counter()
        osc = Phase1Oscillator(state, cfg.phase1)
        self.stats.oscillator_setup_seconds = time.perf_counter() - t_osc

        self.stats.stopped_by = "time_budget"
        t_phase1 = time.perf_counter()
        while time.perf_counter() < loop_deadline:
            if self.stats.iterations >= cfg.max_iterations:
                self.stats.stopped_by = "max_iterations"
                break

            was_infeasible_phase = osc.phase == "infeasible"
            t_step = time.perf_counter()
            osc.step(deadline=loop_deadline)
            t_step_done = time.perf_counter()
            step_seconds = t_step_done - t_step
            self.stats.phase1_step_seconds += step_seconds
            self.stats.longest_phase1_step_seconds = max(
                self.stats.longest_phase1_step_seconds, step_seconds
            )
            if t_step <= loop_deadline < t_step_done:
                self.stats.phase1_steps_crossing_deadline += 1
            self.stats.iterations += 1

            if was_infeasible_phase and osc.phase == "feasible":
                self.stats.infeasible_phase_exits += 1
                self.run_phase2(osc, loop_deadline)

        self.stats.phase1_seconds = time.perf_counter() - t_phase1
        t_finalize = time.perf_counter()
        result = self._finalize(osc, hard_deadline)
        self.stats.finalization_seconds = time.perf_counter() - t_finalize
        self.stats.elapsed_seconds = time.perf_counter() - t0
        self.stats.budget_overrun_seconds = max(
            0.0, self.stats.elapsed_seconds - cfg.time_budget_seconds
        )
        self.stats.best_cost = result.total_cost
        self.stats.feasible = result.is_feasible()
        return result

    def _finalize(self, osc: Phase1Oscillator, hard_deadline: float) -> SolverState:
        if osc.best_state is not None:
            best = osc.best_state
            best.capacity_relaxation_gamma = 1.0
            best.evaluate()
            return best

        # Never found a feasible solution: best-effort repair of the
        # current state with whatever budget is left.
        self.run_phase2(osc, hard_deadline)
        osc.state.capacity_relaxation_gamma = 1.0
        osc.state.evaluate()
        return osc.state


def warmup_solver() -> None:
    """Compile / load every numba kernel and initialise HiGHS on a tiny
    instance. Call once at service start-up so the first request does not pay
    JIT-cache loading (or, on a cold cache, compilation)."""
    from app.solver.mip_repair import warmup as warmup_mip

    rng = np.random.default_rng(0)
    n = 8
    d = rng.uniform(100, 900, (n + 1, n + 1))
    np.fill_diagonal(d, 0.0)
    demands = np.concatenate([[0.0], rng.integers(1, 6, n).astype(float)])
    service = np.zeros(n + 1)
    earliest = np.zeros(n + 1)
    latest = np.full(n + 1, 1.0e6)
    for use_tw in (False, True):  # same kernels, both time-window branches
        engine = SolverEngine(
            d, d / 10.0, demands, service, 10.0, 1.0e9,
            earliest_arrival=earliest if use_tw else None,
            latest_arrival=latest if use_tw else None,
            config=EngineConfig(time_budget_seconds=1.0, max_iterations=30),
        )
        engine.solve()
    # Warm the detailed API signature separately; metrics use details=None.
    from app.solver.state import route_schedule_details
    route_schedule_details([0, 1, 0], d / 10.0, service, earliest, latest, True)
    warmup_mip()
