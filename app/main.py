"""
FastAPI application entry point.

Run locally:   uvicorn app.main:app --reload
Configuration: OSRM_BASE_URL (e.g. http://osrm:5000). Unset/empty = offline
               mode: distances come from the deterministic Haversine fallback.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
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
allowed_origins = [origin.strip() for origin in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if origin.strip()]
if allowed_origins:
    app.add_middleware(
        CORSMiddleware, allow_origins=allowed_origins, allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"], allow_credentials=False,
    )


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # Dashboard currently loads MapLibre and Tailwind from CDNs. Production
    # should self-host these and then tighten script/style directives.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com "
        "https://unpkg.com; style-src 'self' 'unsafe-inline' https://unpkg.com; "
        "img-src 'self' data: https://tile.openstreetmap.org https://*.tile.openstreetmap.org; "
        "connect-src 'self' https://tile.openstreetmap.org https://*.tile.openstreetmap.org; "
        "font-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )
    return response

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
