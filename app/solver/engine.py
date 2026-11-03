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
deadline, so a single slow Phase 1 step cannot blow the budget; the loop
stops slightly early to leave room for the final fallback repair.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional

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


@dataclass
class EngineStats:
    iterations: int = 0
    infeasible_phase_exits: int = 0
    repair_calls: int = 0
    repairs_restored_feasibility: int = 0
    repair_seconds: float = 0.0
    elapsed_seconds: float = 0.0
    best_cost: float = math.inf
    feasible: bool = False
    stopped_by: str = ""
    """"time_budget" or "max_iterations"."""
    last_repair: Optional[MipRepairResult] = None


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
        penalty_weight: float = 100.0,
        tw_penalty_weight: float = 50.0,
    ) -> None:
        self.config = config or EngineConfig()
        if time_budget_seconds is not None:
            self.config.time_budget_seconds = float(time_budget_seconds)

        self._matrices = (distance_matrix, duration_matrix)
        self._demands = demands
        self._service_times = service_times
        self._vehicle_capacity = vehicle_capacity
        self._max_shift_duration = max_shift_duration
        self._earliest = earliest_arrival
        self._latest = latest_arrival
        self._penalty_weight = penalty_weight
        self._tw_penalty_weight = tw_penalty_weight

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
        )
        return state.build_initial_solution(self.config.initial_method)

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
        state = self._build_state()
        osc = Phase1Oscillator(state, cfg.phase1)

        self.stats.stopped_by = "time_budget"
        while time.perf_counter() < loop_deadline:
            if self.stats.iterations >= cfg.max_iterations:
                self.stats.stopped_by = "max_iterations"
                break

            was_infeasible_phase = osc.phase == "infeasible"
            osc.step(deadline=loop_deadline)
            self.stats.iterations += 1

            if was_infeasible_phase and osc.phase == "feasible":
                self.stats.infeasible_phase_exits += 1
                self.run_phase2(osc, loop_deadline)

        result = self._finalize(osc, hard_deadline)
        self.stats.elapsed_seconds = time.perf_counter() - t0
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
