"""
FastAPI application entry point.

Run locally:   uvicorn app.main:app --reload
Configuration: OSRM_BASE_URL (e.g. http://osrm:5000). Unset/empty = offline
               mode: distances come from the deterministic Haversine fallback.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re

import httpx
from contextlib import asynccontextmanager
from functools import lru_cache

from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pathlib import Path

from app.api.routes import router, OptimizationRequest, _optimize, get_osrm_base_url, get_matrix_provider
from app.api.company import router as company_router
from app.api.planning import router as planning_router
from app.api.customers import router as customers_router
from app.api.delivery_orders import router as delivery_orders_router
from app.api.dispatch import router as dispatch_router
from app.api.drivers import management_router as driver_management_router, driver_router
from app.services.jobs import JobManager
from app.services.durable_jobs import DurableJobManager
from app.services import job_journal
from app.services import auth, storage, insights
from app.services.solver_worker import isolated_enabled
from app.services import security, operations, location_share
from app.solver.engine import warmup_solver

logger = logging.getLogger(__name__)

APP_VERSION = "0.1.0"


def storage_init():
    with storage.connect():
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Pay numba cache loading / HiGHS initialisation at boot, not inside the
    first customer request. (On a cold numba cache this also compiles the
    kernels once; they are cached on disk afterwards.)"""
    security.validate_config()
    if security.production():
        try:
            with storage.connect():
                pass
        except Exception:
            raise RuntimeError('Production database initialization failed') from None
        if not all((STATIC / 'vendor' / name).is_file() for name in ('maplibre-gl.js', 'maplibre-gl.css', 'tailwind.css')):
            raise RuntimeError('Production frontend assets missing')
    if not security.production():
        await asyncio.to_thread(storage_init)
    app.state.metrics = operations.Metrics()
    app.state.tenant_limiter = security.WindowLimiter()
    app.state.solver_ready = False
    try:
        await asyncio.to_thread(warmup_solver)
        app.state.solver_ready = True
    except Exception:  # pragma: no cover - startup must not be fatal
        logger.exception("solver warm-up failed; first request will pay JIT cost")
    if job_journal.enabled():
        if not isolated_enabled():
            raise RuntimeError("Durable jobs require isolated worker mode")

        async def execute_job(payload, organization_id):
            result = await _optimize(OptimizationRequest.model_validate(payload),
                                     get_osrm_base_url(), get_matrix_provider(),
                                     force_isolated=True, persist=False, organization_id=organization_id)
            return result.model_dump(mode="json")

        manager = DurableJobManager(execute_job, max_per_organization=3 if security.production() else None)
        await manager.start()
    else:
        manager = JobManager(max_per_organization=3 if security.production() else None)
    app.state.optimization_jobs = manager
    async def expire_location_cache():
        while True:
            await asyncio.sleep(15)
            location_share.sweep()

    cleanup = asyncio.create_task(expire_location_cache())
    try:
        yield
    finally:
        cleanup.cancel()
        try:
            await cleanup
        except asyncio.CancelledError:
            pass
        location_share.clear()
        await manager.close()
        app.state.optimization_jobs = None


app = FastAPI(
    title="VRP Optimization API",
    version=APP_VERSION,
    description="Capacitated VRP with optional time windows on asymmetric road matrices.",
    lifespan=lifespan,
)
allowed_origins = [origin.strip() for origin in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",") if origin.strip()]
if allowed_origins:
    app.add_middleware(
        CORSMiddleware, allow_origins=allowed_origins, allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "Authorization"], allow_credentials=False,
    )


app.add_middleware(security.ProductionGuard)
app.add_middleware(operations.RequestMetrics)


@app.exception_handler(RequestValidationError)
async def sanitized_validation(request: Request, exc: RequestValidationError):
    # Pydantic's default response may echo the input credential or customer data.
    if security.production() or request.url.path == "/session/login" or request.url.path.startswith("/api/v1/driver"):
        return JSONResponse({"detail": "Invalid request"}, status_code=422)
    try:
        return await request_validation_exception_handler(request, exc)
    except ValueError:
        # JSON cannot echo a raw NaN/Infinity supplied by a nonstandard client.
        return JSONResponse({"detail": "Invalid request"}, status_code=422)


@lru_cache(maxsize=1)
def production_script_policy():
    hashes = []
    for name in ("index.html", "login.html", "driver.html"):
        source = (STATIC / name).read_text(encoding="utf-8")
        for script in re.findall(r"<script>(.*?)</script>", source, flags=re.S):
            digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
            hashes.append("'sha256-" + digest + "'")
    return "script-src 'self' " + " ".join(hashes)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/api/v1/", "/session/")) or request.url.path in ("/", "/login", "/driver"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(self)"
        if request.url.path == "/driver" and location_share.enabled()
        else "camera=(), microphone=(), geolocation=()"
    )
    # Dashboard currently loads MapLibre and Tailwind from CDNs. Production
    # should self-host these and then tighten script/style directives.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com "
        "https://unpkg.com; style-src 'self' 'unsafe-inline' https://unpkg.com; "
        "img-src 'self' data: https://tile.openstreetmap.org https://*.tile.openstreetmap.org; "
        "connect-src 'self' https://tile.openstreetmap.org https://*.tile.openstreetmap.org; "
        "font-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )
    if auth.enabled():
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://tile.openstreetmap.org https://*.tile.openstreetmap.org; "
            "connect-src 'self' https://tile.openstreetmap.org https://*.tile.openstreetmap.org; "
            "worker-src 'self' blob:; font-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
    if security.production():
        response.headers["Content-Security-Policy"] = response.headers["Content-Security-Policy"].replace(
            "script-src 'self' 'unsafe-inline'", production_script_policy())
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path in ("/health", "/live", "/ready", "/ops/metrics"):
            response.headers["Cache-Control"] = "no-store"
    return response

app.include_router(router)
app.include_router(company_router)
app.include_router(planning_router)
app.include_router(customers_router)
app.include_router(delivery_orders_router)
app.include_router(dispatch_router)
app.include_router(driver_management_router)
app.include_router(driver_router)
STATIC = Path(__file__).parent / "static"
app.mount("/assets", StaticFiles(directory=STATIC / "vendor", check_dir=False), name="assets")


class SessionLogin(BaseModel):
    token: str = Field(min_length=1, max_length=128)


@app.post("/session/login")
def login(request: Request, body: SessionLogin):
    if not auth.enabled():
        raise HTTPException(404, "Browser sign-in disabled")
    auth.require_origin(request)
    session = auth.create_session(body.token)
    if session is None:
        raise HTTPException(401, "Invalid or expired access credential")
    auth.end_session(request.cookies.get(auth.SESSION_COOKIE, ""))
    token, max_age = session
    response = JSONResponse({"ok": True})
    response.set_cookie(auth.SESSION_COOKIE, token, max_age=max_age,
                        httponly=True, secure=auth.browser_origin().startswith("https://"),
                        samesite="strict", path="/")
    return response


@app.post("/session/logout")
def logout(request: Request):
    auth.require_origin(request)
    auth.end_session(request.cookies.get(auth.SESSION_COOKIE, ""))
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.SESSION_COOKIE, path="/", httponly=True,
                           secure=auth.browser_origin().startswith("https://"), samesite="strict")
    return response


@app.get("/login", include_in_schema=False)
def login_page():
    if not auth.enabled():
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC / "login.html", media_type="text/html")


@app.get("/driver",include_in_schema=False)
def driver_page():
    if not auth.enabled():
        raise HTTPException(404,"Driver sign-in disabled")
    return FileResponse(STATIC / "driver.html",media_type="text/html")


@app.get("/api/v1/insights")
def business_insights(request: Request):
    actor = auth.principal(request)
    return insights.overview(actor.organization_id)


@app.get("/session/workspace")
def workspace(request: Request):
    actor = auth.principal(request)
    info = {"authenticated": auth.enabled(), "role": actor.role,
            "organization_id": actor.organization_id, "async_jobs": isolated_enabled()}
    contact = os.environ.get("ROUTEPILOT_SUPPORT_EMAIL", "").strip()
    # A single conservative mailbox, never raw URLs or header parameters.
    if len(contact) <= 254 and re.fullmatch(r"[A-Za-z0-9._+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", contact):
        info["support_email"] = contact
    if actor.organization_id is not None:
        with storage.connect() as db:
            row = db.execute("SELECT name FROM organizations WHERE id=?", (actor.organization_id,)).fetchone()
            info["organization_name"] = row["name"] if row else ""
    return info



async def probe_osrm(base_url: str) -> bool:
    """Fast, bounded real OSRM probe: an HTTP 200 alone isn't enough."""
    if not base_url:
        return False
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(0.3)) as client:
            response = await client.get(
                base_url.rstrip("/") + "/nearest/v1/driving/11.582,48.135",
                params={"number": 1},
            )
            response.raise_for_status()
            data = response.json()
            return data.get("code") == "Ok" and bool(data.get("waypoints"))
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False


@app.get("/health", tags=["ops"])
async def health() -> dict:
    osrm_url = os.environ.get("OSRM_BASE_URL", "").strip()
    return {
        "status": "ok",
        "version": APP_VERSION,
        "solver_ready": bool(getattr(app.state, "solver_ready", False)),
        "job_supervisor_ready": bool(getattr(getattr(app.state, "optimization_jobs", None), "healthy", True)),
        "osrm_connected": await probe_osrm(osrm_url),
        "osrm_url": "" if security.production() else osrm_url,
    }


@app.get("/live", include_in_schema=False)
def live():
    return JSONResponse({"status":"alive"}, headers={"Cache-Control":"no-store"})


@app.get("/ready", include_in_schema=False)
async def ready(request: Request):
    manager = getattr(request.app.state, "optimization_jobs", None)
    supervisor = manager is not None and getattr(manager, "healthy", True) and not manager.closed
    if isinstance(manager, DurableJobManager):
        supervisor = supervisor and manager.loop_task is not None and not manager.loop_task.done()
    database = await asyncio.to_thread(operations.database_ready)
    url = os.environ.get("OSRM_BASE_URL", "").strip()
    routing = await probe_osrm(url) if url else not security.production()
    checks = {"solver":bool(getattr(request.app.state,"solver_ready",False)),
              "database":database,"job_supervisor":bool(supervisor),"routing":routing}
    good = all(checks.values())
    return JSONResponse({"status":"ready" if good else "not_ready","checks":checks},
                        status_code=200 if good else 503, headers={"Cache-Control":"no-store"})


@app.get("/ops/metrics", include_in_schema=False)
def operator_metrics(request: Request):
    if not operations.operator_allowed(request):
        raise HTTPException(404,"Not found")
    metrics = getattr(request.app.state,"metrics",None)
    if metrics is None:
        raise HTTPException(503,"Metrics unavailable")
    return JSONResponse(metrics.snapshot(), headers={"Cache-Control":"no-store"})


@app.get("/", include_in_schema=False)
def dashboard(request: Request):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    if auth.enabled():
        if auth.session_actor(request.cookies.get(auth.SESSION_COOKIE, "")) is None:
            return RedirectResponse("/login", status_code=303)
        if not all((STATIC / "vendor" / name).is_file() for name in ("maplibre-gl.js", "maplibre-gl.css", "tailwind.css")):
            return HTMLResponse("Dashboard assets missing. Run scripts/build_frontend.sh.", status_code=503)
        html = html.replace('<script src="https://cdn.tailwindcss.com"></script>',
                            '<link rel="stylesheet" href="/assets/tailwind.css">')
        html = html.replace("https://unpkg.com/maplibre-gl@5.24.1/dist/", "/assets/")
    return HTMLResponse(html)
