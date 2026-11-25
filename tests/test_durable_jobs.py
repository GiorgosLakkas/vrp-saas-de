"""Durable dispatcher lifecycle and restart regression tests."""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import job_journal
from app.services.durable_jobs import DurableJobManager
from app.services.jobs import TERMINAL


@pytest.fixture
def local_db(monkeypatch,tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL",raising=False)
    monkeypatch.setenv("DATABASE_PATH",str(tmp_path/"jobs.db"))
    monkeypatch.setenv("ROUTEPILOT_JOB_STORE","durable")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE","isolated")
    monkeypatch.delenv("OSRM_BASE_URL",raising=False)


def payload():
    return {"depot":{"lat":48.13,"lon":11.57},
            "vehicles":[{"id":"V1","capacity":30}],
            "orders":[{"id":"A","lat":48.14,"lon":11.58,"demand":4}],
            "solver_config":{"max_iterations":2,"time_limit_seconds":15}}


async def wait_terminal(manager,job_id):
    async with asyncio.timeout(10):
        while True:
            job = await manager.get(job_id,None)
            if job["status"] in TERMINAL:
                return job
            await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_resume_queued_and_cancel_running(local_db):
    journal = job_journal.Journal()
    journal.open()
    queued = journal.submit(None,payload())
    journal.close()
    started = asyncio.Event()
    async def execute(request,owner):
        started.set()
        await asyncio.Event().wait()
    manager = DurableJobManager(execute)
    await manager.start()
    try:
        await asyncio.wait_for(started.wait(),10)
        assert (await manager.get(queued["id"],None))["status"] == "running"
        await manager.cancel(queued["id"],None)
        assert (await wait_terminal(manager,queued["id"]))["status"] == "cancelled"
    finally:
        await manager.close()


def test_durable_api_actual_solver_and_restart(local_db):
    with TestClient(app) as client:
        response = client.post("/api/v1/optimization-jobs",json=payload())
        assert response.status_code == 202,response.text
        job = response.json()
        url = "/api/v1/optimization-jobs/"+job["id"]
        deadline = time.monotonic()+60
        while job["status"] not in TERMINAL and time.monotonic()<deadline:
            time.sleep(.1)
            job = client.get(url).json()
        assert job["status"] == "succeeded",job
        assert job["result"]["served_orders_count"] == 1
        assert len(client.get("/api/v1/runs").json()) == 1
    with TestClient(app) as client:
        assert client.get(url).json() == job
        assert client.get("/api/v1/optimization-jobs").json()[0]["id"] == job["id"]
        assert len(client.get("/api/v1/runs").json()) == 1
