"""Opt-in production request guard and bounded, process-local admission limits.

The reverse proxy must independently enforce connection/header limits and
distributed rate limits. Never read forwarded IP headers in application code.
"""
from __future__ import annotations

import asyncio
import math
import os
import threading
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.responses import JSONResponse

MAX_BODY_BYTES = 1024 * 1024
BODY_TIMEOUT_SECONDS = 10
WINDOW_SECONDS = 60


def production():
    mode = os.environ.get("ROUTEPILOT_DEPLOYMENT_MODE", "development").strip().lower()
    if mode not in ("development", "production"):
        raise RuntimeError("Invalid ROUTEPILOT_DEPLOYMENT_MODE")
    return mode == "production"


def validate_config():
    if not production():
        return
    from app.services import auth, storage
    from app.services.solver_worker import isolated_enabled
    if not auth.enabled() or not isolated_enabled() or not storage.database_url():
        raise RuntimeError("Production requires authentication, isolated workers and PostgreSQL")
    origin = urlsplit(auth.browser_origin())
    if origin.scheme != "https" or origin.hostname in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("Production requires an explicit non-loopback HTTPS public origin")
    if os.environ.get("CORS_ALLOWED_ORIGINS", "").strip():
        raise RuntimeError("Production is same-origin only; unset CORS_ALLOWED_ORIGINS")


class WindowLimiter:
    """Bounded fixed windows, fail closed at capacity; no active-key eviction."""
    def __init__(self, max_keys=10000, clock=time.monotonic):
        self.max_keys = max_keys
        self.clock = clock
        self.lock = threading.Lock()
        self.entries = {}
        self.next_cleanup = 0

    def admit(self, key, limit, seconds=WINDOW_SECONDS):
        with self.lock:
            now = self.clock()
            if now >= self.next_cleanup:
                self.entries = {k: v for k, v in self.entries.items() if v[0] > now}
                self.next_cleanup = now + 5
            entry = self.entries.get(key)
            if entry is None or entry[0] <= now:
                if entry is None and len(self.entries) >= self.max_keys:
                    # Reclaim expired entries before refusing any new identity.
                    self.entries = {k: v for k, v in self.entries.items() if v[0] > now}
                    if len(self.entries) >= self.max_keys:
                        return seconds
                self.entries[key] = (now + seconds, 1)
                return None
            end, count = entry
            if count >= limit:
                return max(1, math.ceil(end - now))
            self.entries[key] = (end, count + 1)
            return None


def reject(detail, status, retry=None):
    headers = {"Cache-Control": "no-store"}
    if retry is not None:
        headers["Retry-After"] = str(retry)
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def enforce_actor(request, actor):
    """Called after authentication, once per request, using trusted tenant ID."""
    if not production() or getattr(request.state, "tenant_admitted", False):
        return
    path = request.url.path
    if request.method == "POST" and (path in ("/api/v1/optimize", "/api/v1/optimization-jobs", "/api/v1/evaluate-routes")
                                     or (path.startswith("/api/v1/dispatches/") and path.endswith("/reoptimization-preview"))):
        group, limit = "compute", 12
    elif request.method == "POST" and path == "/api/v1/geocode-orders":
        group, limit = "geocode", 6
    elif request.method not in ("GET", "HEAD", "OPTIONS"):
        group, limit = "write", 60
    else:
        group, limit = "read", 300
    limiter = request.app.state.tenant_limiter
    retry = limiter.admit((actor.organization_id, group), limit)
    if retry is not None:
        raise HTTPException(429, "Company request limit reached", headers={"Retry-After": str(retry)})
    request.state.tenant_admitted = True


class ProductionGuard:
    def __init__(self, app):
        self.app = app
        self.limiter = WindowLimiter()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not production():
            await self.app(scope, receive, send)
            return
        from app.services.auth import browser_origin
        path = scope["path"]
        headers = scope["headers"]
        hosts = [value.decode("latin-1").lower() for key, value in headers if key == b"host"]
        expected = urlsplit(browser_origin()).netloc.lower()
        # Only the internal loopback container health probe may use plain HTTP.
        peer = (scope.get("client") or ("unknown", 0))[0]
        internal_health = (path in ("/health", "/live", "/ready", "/ops/metrics") and peer in ("127.0.0.1", "::1")
                           and hosts in (["localhost:8000"], ["127.0.0.1:8000"]))
        if not internal_health and (hosts != [expected] or scope.get("scheme") != "https"):
            await reject("Untrusted host or insecure transport", 400)(scope, receive, send)
            return
        if path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
            await reject("Not found", 404)(scope, receive, send)
            return
        if not internal_health:
            retry = self.limiter.admit((peer, "all"), 600)
            if retry is None and path in ("/session/login","/api/v1/driver/session/login"):
                retry = self.limiter.admit((peer, "driver-login" if path.startswith("/api/") else "login"), 15)
            if retry is not None:
                await reject("Request limit reached", 429, retry)(scope, receive, send)
                return
        if scope["method"] in ("POST", "PUT", "PATCH", "DELETE"):
            lengths = [value for key, value in headers if key == b"content-length"]
            if len(lengths) > 1 or (lengths and (not lengths[0].isdigit() or len(lengths[0]) > 20)):
                await reject("Invalid content length", 400)(scope, receive, send)
                return
            if lengths and int(lengths[0]) > MAX_BODY_BYTES:
                await reject("Request body too large", 413)(scope, receive, send)
                return
            chunks = bytearray()
            try:
                async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(chunks) + len(chunk) > MAX_BODY_BYTES:
                            await reject("Request body too large", 413)(scope, receive, send)
                            return
                        chunks.extend(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                await reject("Request body timeout", 408)(scope, receive, send)
                return
            if lengths and int(lengths[0]) != len(chunks):
                await reject("Invalid content length", 400)(scope, receive, send)
                return
            delivered = False
            original_receive = receive

            async def replay():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": bytes(chunks), "more_body": False}
                return await original_receive()

            receive = replay
        await self.app(scope, receive, send)
