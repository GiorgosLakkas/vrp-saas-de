"""Tenant API authorization and job ownership regression tests."""
import asyncio
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import auth, storage
from app.services.jobs import JobManager


@pytest.fixture
def tenant_client(monkeypatch, tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "tenant.db"))
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    a = auth.create_organization("A")
    b = auth.create_organization("B")
    accounts = [auth.create_account(org, role, role) for org, role in
                [(a, "dispatcher"), (b, "dispatcher"), (a, "viewer")]]
    keys = [auth.issue_key(account) for account in accounts]
    headers = [{"Authorization": "Bearer " + token} for _, token in keys]
    with TestClient(app) as client:
        yield client, a, b, headers, keys


def test_api_access_and_cross_tenant_profile_run_isolation(tenant_client, monkeypatch):
    client, a, b, (ha, hb, hv), keys = tenant_client
    for endpoint in ("profiles", "runs", "demo-scenario", "auth/me"):
        assert client.get("/api/v1/" + endpoint).status_code == 401
    assert client.get("/api/v1/auth/me", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert client.get("/api/v1/auth/me", headers=ha).json()["organization_id"] == a
    demo = client.get("/api/v1/demo-scenario", headers=ha).json()
    profile = {k: demo[k] for k in ("depot", "vehicles", "solver_config")}
    profile["name"] = "Tenant A"
    assert client.post("/api/v1/profiles", json=profile, headers=hv).status_code == 403
    created = client.post("/api/v1/profiles", json=profile, headers=ha)
    assert created.status_code == 201, created.text
    item = created.json()
    assert client.get("/api/v1/profiles", headers=hv).json() == [item]
    assert client.get("/api/v1/profiles", headers=hb).json() == []
    url = "/api/v1/profiles/" + str(item["id"])
    assert client.delete(url, headers=hb).status_code == 404
    assert client.delete(url, headers=hv).status_code == 403
    demo["orders"] = demo["orders"][:1]
    demo["solver_config"]["max_iterations"] = 2
    demo["solver_config"]["time_limit_seconds"] = 5
    result = client.post("/api/v1/optimize", json=demo, headers=ha)
    assert result.status_code == 200, result.text
    history = client.get("/api/v1/runs", headers=ha).json()
    assert len(history) == 1
    run_url = "/api/v1/runs/" + str(history[0]["id"])
    assert client.get(run_url, headers=hb).status_code == 404
    assert client.get(run_url, headers=hv).json()["response"] == result.json()
    assert auth.revoke_key(keys[0][0])
    assert client.get("/api/v1/runs", headers=ha).status_code == 401
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "local")
    assert client.get("/api/v1/profiles").json() == []
    assert client.get(run_url).status_code == 404


def test_expired_key_rejected(tenant_client):
    client, _, _, (ha, _, _), keys = tenant_client
    with storage.connect() as conn:
        conn.execute("UPDATE access_keys SET expires_at=? WHERE id=?", (int(time.time()) - 1, keys[0][0]))
    assert client.get("/api/v1/auth/me", headers=ha).status_code == 401


@pytest.mark.asyncio
async def test_job_scope_and_shutdown():
    manager = JobManager()
    event = asyncio.Event()

    async def execute():
        await event.wait()
        return {}

    async def persist(result):
        pytest.fail("cancelled work must not persist")

    a = manager.submit(execute, persist, organization_id="a")
    b = manager.submit(execute, persist, organization_id="b")
    try:
        for scope in (None, "b"):
            with pytest.raises(HTTPException) as exc:
                manager.get(a.id, scope)
            assert exc.value.status_code == 404
            with pytest.raises(HTTPException) as exc:
                manager.cancel(a.id, scope)
            assert exc.value.status_code == 404
        assert manager.get(a.id, "a") is a
        assert manager.cancel(b.id, "b").status == "cancelled"
    finally:
        await manager.close()
    assert a.status == "cancelled"
