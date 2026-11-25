"""Production configuration, admission, transport, body and credential safeguards."""
import asyncio
import base64
import hashlib
import re

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app, STATIC
from app.services import auth, security
from app.services.jobs import JobManager


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("ROUTEPILOT_DEPLOYMENT_MODE", "production")
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE", "isolated")
    monkeypatch.setenv("ROUTEPILOT_PUBLIC_ORIGIN", "https://routepilot.test")
    monkeypatch.setenv("ROUTEPILOT_DATABASE_URL", "postgresql://example/test")
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)


def test_production_configuration_fails_closed(production, monkeypatch):
    security.validate_config()
    for variable, bad in (
        ("ROUTEPILOT_AUTH_MODE", "local"),
        ("ROUTEPILOT_WORKER_MODE", "thread"),
        ("ROUTEPILOT_DATABASE_URL", ""),
        ("ROUTEPILOT_PUBLIC_ORIGIN", "http://localhost:8000"),
        ("CORS_ALLOWED_ORIGINS", "*"),
    ):
        with monkeypatch.context() as mp:
            mp.setenv(variable, bad)
            with pytest.raises(RuntimeError):
                security.validate_config()


def test_fixed_window_is_bounded_and_recovers():
    now = [0.0]
    limiter = security.WindowLimiter(max_keys=2, clock=lambda: now[0])
    assert limiter.admit("a", 2) is None
    assert limiter.admit("a", 2) is None
    assert limiter.admit("a", 2) == 60
    assert limiter.admit("b", 2) is None
    assert limiter.admit("c", 2) == 60
    assert len(limiter.entries) == 2
    now[0] = 60.0
    assert limiter.admit("c", 2) is None
    assert limiter.admit("a", 2) is None


def test_guard_and_csp(production, monkeypatch):
    # No lifespan: test transport/headers independently of external services.
    client = TestClient(app, base_url="https://routepilot.test")
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/login", headers={"Host":"foreign.test"}).status_code == 400
    assert client.get("http://routepilot.test/login", headers={"X-Forwarded-Proto":"https"}).status_code == 400
    response = client.get("/login")
    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == "max-age=31536000"
    csp = response.headers["content-security-policy"]
    script_policy = next(d for d in csp.split(";") if d.strip().startswith("script-src"))
    assert "'unsafe-inline'" not in script_policy
    for name in ("index.html", "login.html"):
        html = (STATIC / name).read_text(encoding="utf-8")
        for script in re.findall(r"<script>(.*?)</script>", html, flags=re.S):
            digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
            assert "'sha256-" + digest + "'" in script_policy
    assert client.post("/session/login", content=b"x"*(security.MAX_BODY_BYTES+1)).status_code == 413
    secret = "not-a-real-secret-" * 20
    invalid = client.post("/session/login", json={"token":secret})
    assert invalid.status_code == 422
    assert secret not in invalid.text
    # Force a clean limiter for this independent test of the login budget.
    async def downstream(scope, receive, send):
        from starlette.responses import JSONResponse
        await JSONResponse({"ok":True})(scope, receive, send)
    guard = security.ProductionGuard(downstream)
    from httpx import ASGITransport, AsyncClient
    async def login_budget():
        async with AsyncClient(transport=ASGITransport(app=guard), base_url="https://routepilot.test") as c:
            for _ in range(15):
                assert (await c.post("/session/login",json={})).status_code == 200
            rejected = await c.post("/session/login",json={})
            assert rejected.status_code == 429 and rejected.headers["retry-after"]
    asyncio.run(login_budget())


@pytest.mark.asyncio
async def test_streamed_body_limit_and_timeout(production, monkeypatch):
    async def downstream(scope, receive, send):
        pytest.fail("Oversized or stalled requests must never reach application")
    guard = security.ProductionGuard(downstream)
    scope = {"type":"http","path":"/session/login","method":"POST","scheme":"https",
             "headers":[(b"host",b"routepilot.test")],"client":("1.2.3.4",1234)}
    messages = iter([{"type":"http.request","body":b"x"*8,"more_body":True},
                     {"type":"http.request","body":b"x"*8,"more_body":False}])
    monkeypatch.setattr(security,"MAX_BODY_BYTES",10)
    sent = []
    async def receive():
        return next(messages)
    async def send(message):
        sent.append(message)
    await guard(scope,receive,send)
    assert sent[0]["status"] == 413
    sent.clear()
    monkeypatch.setattr(security,"BODY_TIMEOUT_SECONDS",0.01)
    async def stalled():
        await asyncio.sleep(1)
    await guard(scope,stalled,send)
    assert sent[0]["status"] == 408


def test_company_admission_is_shared_across_accounts(production):
    from starlette.requests import Request
    from types import SimpleNamespace
    limiter = security.WindowLimiter()
    def request():
        return Request({"type":"http","path":"/api/v1/optimize","method":"POST",
                        "headers":[],"app":SimpleNamespace(state=SimpleNamespace(tenant_limiter=limiter))})
    for i in range(12):
        req = request()
        actor = auth.Principal("a",str(i),"dispatcher")
        security.enforce_actor(req,actor)
        security.enforce_actor(req,actor)
    with pytest.raises(HTTPException) as exc:
        security.enforce_actor(request(),auth.Principal("a","another","dispatcher"))
    assert exc.value.status_code == 429
    security.enforce_actor(request(),auth.Principal("b","another","dispatcher"))


@pytest.mark.asyncio
async def test_outstanding_jobs_per_company():
    manager = JobManager(max_per_organization=1)
    event = asyncio.Event()
    async def execute():
        await event.wait()
        return {}
    async def persist(result):
        pass
    try:
        first = manager.submit(execute,persist,organization_id="a")
        with pytest.raises(HTTPException) as exc:
            manager.submit(execute,persist,organization_id="a")
        assert exc.value.status_code == 429
        manager.submit(execute,persist,organization_id="b")
        manager.cancel(first.id,"a")
        await asyncio.sleep(0)
    finally:
        await manager.close()
