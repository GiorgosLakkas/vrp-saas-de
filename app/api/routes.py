"""
FastAPI routes for the VRP optimization API.

Owns:
- `POST /api/v1/optimize`: accepts depot/customer/vehicle definitions,
  obtains the distance/duration matrices via app/services/osrm.py, runs
  app/solver/engine.py, and serializes the resulting routes back to the
  caller.

Rules (see CLAUDE.md):
- This layer only maps request/response schemas to/from solver state; no
  solver internals (local search, MIP repair) or distance computation
  belong here.
"""

from __future__ import annotations

from fastapi import APIRouter

# from pydantic import BaseModel
# from app.services.osrm import OSRMClient
# from app.solver.engine import SolverEngine

router = APIRouter(prefix="/api/v1")


@router.post("/optimize")
async def optimize():
    """Accept a VRP optimization request and return optimized routes."""
    raise NotImplementedError
