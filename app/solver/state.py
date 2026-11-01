"""
Solution state for the VRP solver.

Owns:
- Route arrays (vehicle -> ordered list of node indices, depot = 0).
- Per-route load and duration trackers (capacity, duration = driving time
  + service_time).
- Time-window arrival propagation (earliest_arrival / latest_arrival).
- The objective evaluator.

Rules (see CLAUDE.md):
- No Euclidean/haversine distance. All cost reads come from
  `distance_matrix[i, j]` (meters) and `duration_matrix[i, j]` (seconds),
  pre-computed and passed in from app/services/osrm.py. Matrices may be
  asymmetric; never assume distance_matrix[i, j] == distance_matrix[j, i].
- Node 0 is always the depot; nodes 1..N are customers.
- Hot-path evaluation loops belong here but should be JIT-compiled with
  numba (@njit) once implemented -- do not write commercial-solver calls
  in this module.
"""

from __future__ import annotations

import numpy as np

# from numba import njit


class SolverState:
    """Mutable VRP solution state: routes, loads, durations, objective."""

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
    ) -> None:
        raise NotImplementedError

    def evaluate(self) -> float:
        """Return the total objective value of the current state."""
        raise NotImplementedError

    def is_feasible(self) -> bool:
        """Check capacity, shift duration, and time-window feasibility."""
        raise NotImplementedError
