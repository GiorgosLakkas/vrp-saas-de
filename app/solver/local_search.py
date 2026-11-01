"""
Local search for the VRP solver (Phase 1).

Owns:
- The promises matrix (candidate move / neighbor scoring structure).
- Local search operators (e.g. relocate, 2-opt*, exchange, Or-opt) over
  route arrays defined in app/solver/state.py.
- Phase 1 infeasible-space oscillation: deliberately allowing and
  penalizing infeasible moves (capacity / duration / time-window
  violations) to escape local optima, before Phase 2 MIP repair tightens
  the solution back to feasibility.

Rules (see CLAUDE.md):
- No Euclidean/haversine distance -- read strictly from
  `distance_matrix[i, j]` / `duration_matrix[i, j]` passed in via state.
- Hot loops (move evaluation, delta computation) must be implemented with
  numba `@njit` functions, not plain Python loops, once implemented.
- This module must not call into app/solver/mip_repair.py directly;
  orchestration between phases lives in app/solver/engine.py.
"""

from __future__ import annotations

import numpy as np

# from numba import njit


def build_promises_matrix(distance_matrix: np.ndarray, k_neighbors: int) -> np.ndarray:
    """Build a sparse candidate-neighbor ("promises") matrix per node."""
    raise NotImplementedError


def run_local_search(state, promises_matrix: np.ndarray, allow_infeasible: bool = True):
    """Run Phase 1 local search / infeasible-space oscillation on `state`."""
    raise NotImplementedError
