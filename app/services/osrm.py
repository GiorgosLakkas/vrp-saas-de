"""
Async client for OSRM matrix extraction.

Calls OSRM's `/table/v1/driving/` endpoint to build the asymmetric
`distance_matrix` (meters) and `duration_matrix` (seconds) that the solver
(app/solver/*) consumes. This is the ONLY place in the codebase that should
talk to OSRM or compute distances/durations from coordinates -- once the
matrices leave this module, downstream solver code must treat them as
opaque pre-computed NumPy arrays (see CLAUDE.md rule 2).

Node 0 is the depot; nodes 1..N are customers. The coordinate ordering
passed in must match that convention so the returned matrices line up with
solver state indexing.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# import httpx


@dataclass
class OSRMMatrixResult:
    distance_matrix: np.ndarray  # meters, shape (N+1, N+1)
    duration_matrix: np.ndarray  # seconds, shape (N+1, N+1)


class OSRMClient:
    """Async client for an OSRM server's table (matrix) service."""

    def __init__(self, base_url: str, timeout_seconds: float = 30.0) -> None:
        raise NotImplementedError

    async def get_matrix(
        self, coordinates: list[tuple[float, float]]
    ) -> OSRMMatrixResult:
        """Fetch distance/duration matrices for `coordinates` (lon, lat)

        `coordinates[0]` must be the depot; `coordinates[1:]` the
        customers, in the same order used by solver state.
        """
        raise NotImplementedError
