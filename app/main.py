"""
FastAPI application entry point.

Run locally:   uvicorn app.main:app --reload
Configuration: OSRM_BASE_URL (e.g. http://osrm:5000). Unset/empty = offline
               mode: distances come from the deterministic Haversine fallback.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from pathlib import Path

from app.api.routes import router
from app.solver.engine import warmup_solver

logger = logging.getLogger(__name__)

APP_VERSION = "0.1.0"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Pay numba cache loading / HiGHS initialisation at boot, not inside the
    first customer request. (On a cold numba cache this also compiles the
    kernels once; they are cached on disk afterwards.)"""
    app.state.solver_ready = False
    try:
        await asyncio.to_thread(warmup_solver)
        app.state.solver_ready = True
    except Exception:  # pragma: no cover - startup must not be fatal
        logger.exception("solver warm-up failed; first request will pay JIT cost")
    yield


app = FastAPI(
    title="VRP Optimization API",
    version=APP_VERSION,
    description="Capacitated VRP with optional time windows on asymmetric road matrices.",
    lifespan=lifespan,
)
app.include_router(router)


@app.get("/health", tags=["ops"])
async def health() -> dict:
    return {
        "status": "ok",
        "version": APP_VERSION,
        "solver_ready": bool(getattr(app.state, "solver_ready", False)),
    }


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "index.html", media_type="text/html")
