"""Low-cardinality process metrics and non-migrating readiness checks."""
import logging
import os
import time
import threading
import json

from app.services import storage

logger = logging.getLogger("uvicorn.error")
GROUPS = {"optimize", "optimization-jobs", "evaluate-routes", "geocode-orders",
          "profiles", "runs", "scenarios", "company", "insights", "auth", "health", "ready"}


def group(path):
    if path.startswith("/api/v1/"):
        name = path.split("/")[3]
        return name if name in GROUPS else "other"
    if path.startswith("/session/"):
        return "session"
    return {"/health":"health", "/ready":"ready", "/live":"live",
            "/":"dashboard", "/login":"login"}.get(path, "other")


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.counts = {}

    def record(self, category, status, elapsed):
        key = (category, str(status // 100) + "xx")
        with self.lock:
            row = self.counts.setdefault(key, [0, 0.0])
            row[0] += 1
            row[1] += elapsed

    def snapshot(self):
        with self.lock:
            return {"uptime_seconds": round(time.monotonic() - self.started, 2),
                    "http": [{"group": key[0], "status_class": key[1],
                              "count": value[0], "duration_seconds_sum": round(value[1], 6)}
                             for key, value in sorted(self.counts.items())]}


class RequestMetrics:
    """Record only fixed route categories, status and elapsed time."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        category = group(scope["path"])
        status = 500

        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
        try:
            await self.app(scope, receive, capture)
        finally:
            elapsed = time.monotonic() - started
            application = scope.get("app")
            metrics = getattr(getattr(application, "state", None), "metrics", None)
            if metrics is not None:
                metrics.record(category, status, elapsed)
            if os.environ.get("ROUTEPILOT_OPERATIONS_LOG", "0") == "1":
                logger.info("%s", json.dumps({"event":"http_request","group":category,
                                               "status":status,"duration_ms":round(elapsed*1000,2)}))


def database_ready():
    """Read-only schema probe: never create a database or run migrations."""
    try:
        url = storage.database_url()
        if url:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict
            options = conninfo_to_dict(url).get("options","")
            with psycopg.connect(url, connect_timeout=2, options=options+" -c statement_timeout=1000 -c lock_timeout=1000") as conn:
                rows = conn.execute("SELECT version FROM routepilot_schema_migrations ORDER BY version").fetchall()
        else:
            import sqlite3
            path = storage.database_path().resolve()
            with sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1) as conn:
                try:
                    rows = conn.execute("SELECT version FROM routepilot_schema_migrations ORDER BY version").fetchall()
                finally:
                    conn.close()
        return [row[0] for row in rows] == list(range(1,storage.SCHEMA_VERSION+1))
    except Exception:
        return False


def operator_allowed(request):
    # Never expose cross-tenant process metrics via the public reverse proxy.
    # Requires the exact loopback peer and internal health-probe Host.
    return (request.client is not None and request.client.host in ("127.0.0.1","::1")
            and request.headers.get("host") in ("localhost:8000","127.0.0.1:8000"))
