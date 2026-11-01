"""
Phase 2 micro-surgery MIP repair for the VRP solver.

Owns:
- Formulation and solving of small, localized Mixed-Integer Programs that
  repair infeasibilities (capacity, shift duration, time windows) left
  over from Phase 1 local search, or tighten a near-optimal neighborhood.

Rules (see CLAUDE.md):
- MUST use `highspy` (HiGHS) exclusively for MIP solving. Never import or
  reference `gurobipy` or any other commercial solver.
- Cost coefficients in the MIP must be derived from `distance_matrix` /
  `duration_matrix` entries passed in -- never recomputed from
  coordinates.
- This module must not call into app/solver/local_search.py directly;
  orchestration between phases lives in app/solver/engine.py.
"""

from __future__ import annotations

import numpy as np

# import highspy


def repair_segment(state, route_indices: np.ndarray):
    """Run micro-surgery MIP repair on a localized segment of `state`.

    Builds and solves a small HiGHS MIP over the given route segment,
    respecting capacity, duration, and time-window constraints, and
    returns an updated (feasible, locally optimal) segment ordering.
    """
    raise NotImplementedError


def _build_highs_model(state, route_indices: np.ndarray):
    """Construct the HiGHS (highspy) model for a repair subproblem."""
    raise NotImplementedError
