"""Sprint 11B queue and API contract tests."""
from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.services.jobs import JobManager, TERMINAL


async def until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(poll(), 5)


@pytest.mark.asyncio
async def test_fifo_queue_capacity_cancellation_and_persistence():
    manager = JobManager(max_running=1, max_queued=2)
    release = asyncio.Event()
    started = []
    saved = []

    def work(label):
        async def execute():
            started.append(label)
            await release.wait()
            return {"label": label}
        return execute

    async def persist(result):
        saved.append(result["label"])

    try:
        a = manager.submit(work("a"), persist)
        b = manager.submit(work("b"), persist)
        c = manager.submit(work("c"), persist)
        assert a.status == "running"
        assert b.status == c.status == "queued"
        with pytest.raises(HTTPException) as exc:
            manager.submit(work("d"), persist)
        assert exc.value.status_code == 503
        await until(lambda: started == ["a"])
        assert manager.cancel(b.id).status == "cancelled"
        assert manager.cancel(a.id).status == "cancelling"
        await until(lambda: started == ["a", "c"])
        assert a.status == "cancelled"
        release.set()
        await until(lambda: c.status == "succeeded")
        assert c.result == {"label": "c"}
        assert saved == ["c"]
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_finalizing_job_cannot_be_cancelled_and_shutdown_drains():
    manager = JobManager()
    release = asyncio.Event()

    async def execute():
        return {"result": True}

    async def persist(result):
        await release.wait()

    job = manager.submit(execute, persist)
    try:
        await until(lambda: job.status == "finalizing")
        with pytest.raises(HTTPException) as exc:
            manager.cancel(job.id)
        assert exc.value.status_code == 409
        close_task = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        assert not close_task.done()
        release.set()
        await close_task
        assert job.status == "succeeded"
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
async def test_failure_retention_and_cancel_before_task_starts():
    manager = JobManager(max_finished=1)

    async def execute():
        raise HTTPException(504, "Solver deadline exceeded")

    async def persist(result):
        pytest.fail("failed or cancelled jobs cannot persist")

    try:
        a = manager.submit(execute, persist)
        manager.cancel(a.id)
        await until(lambda: a.status == "cancelled")
        b = manager.submit(execute, persist)
        await until(lambda: b.status == "failed")
        assert b.error == {"status_code": 504, "detail": "Solver deadline exceeded"}
        with pytest.raises(HTTPException) as exc:
            manager.get(a.id)
        assert exc.value.status_code == 404
    finally:
        await manager.close()


def payload():
    return {
        "depot": {"lat": 48.13, "lon": 11.57},
        "vehicles": [{"id": "V1", "capacity": 30}],
        "orders": [{"id": "A", "lat": 48.14, "lon": 11.58, "demand": 4}],
        "solver_config": {"max_iterations": 2, "time_limit_seconds": 15},
    }


def test_async_job_api_real_solver_and_history(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE", "isolated")
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    with TestClient(app) as client:
        response = client.post("/api/v1/optimization-jobs", json=payload())
        assert response.status_code == 202, response.text
        job = response.json()
        url = "/api/v1/optimization-jobs/" + job["id"]
        deadline = time.monotonic() + 60
        while job["status"] not in TERMINAL and time.monotonic() < deadline:
            time.sleep(0.05)
            job = client.get(url).json()
        assert job["status"] == "succeeded", job
        assert job["result"]["served_orders_count"] == 1
        assert len(client.get("/api/v1/runs").json()) == 1
        assert client.delete(url).json()["status"] == "succeeded"
        assert client.get(url + "unknown").status_code == 404


def test_job_mode_is_opt_in(monkeypatch):
    monkeypatch.delenv("ROUTEPILOT_WORKER_MODE", raising=False)
    with TestClient(app) as client:
        assert client.post("/api/v1/optimization-jobs", json=payload()).status_code == 503
