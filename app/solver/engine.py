"""
Main solver loop for the VRP engine.

Owns:
- Coordination between Phase 1 (app/solver/local_search.py) and Phase 2
  (app/solver/mip_repair.py) against a shared app/solver/state.py
  SolverState.
- Top-level stopping criteria (time budget, iteration cap, convergence).

Rules (see CLAUDE.md):
- This is the only module allowed to orchestrate calls between
  local_search.py and mip_repair.py; they must not call each other.
- Takes pre-computed `distance_matrix` / `duration_matrix` as input
  (from app/services/osrm.py) -- never computes distances itself.
"""

from __future__ import annotations

import numpy as np

from app.solver.state import SolverState

# from app.solver.local_search import build_promises_matrix, run_local_search
# from app.solver.mip_repair import repair_segment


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
        earliest_arrival: np.ndarray | None = None,
        latest_arrival: np.ndarray | None = None,
        time_budget_seconds: float = 30.0,
    ) -> None:
        raise NotImplementedError

    def solve(self) -> SolverState:
        """Run the Phase 1 / Phase 2 loop and return the final solution state."""
        raise NotImplementedError
