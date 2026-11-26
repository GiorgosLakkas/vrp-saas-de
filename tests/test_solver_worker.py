"""Sprint 11A supervisor and API contracts (offline; no paid infrastructure)."""
from __future__ import annotations

import asyncio
import os
import sys

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.main import app
from app.services.solver_worker import WorkerError, WorkerTimeout, _supervise


def child(code):
    return [sys.executable, "-c", code]


READY_CODE = "import sys,time; print('ROUTEPILOT_READY',flush=True); sys.stdin.read(1); "


@pytest.mark.asyncio
async def test_supervisor_success():
    await _supervise(child(READY_CODE + "sys.exit(0)"),
                     execution_seconds=5, startup_seconds=5)


@pytest.mark.asyncio
async def test_supervisor_accepts_native_startup_output():
    await _supervise(
        child("print('native startup log',flush=True); " + READY_CODE + "sys.exit(0)"),
        execution_seconds=5, startup_seconds=5,
    )


@pytest.mark.asyncio
async def test_supervisor_startup_timeout():
    with pytest.raises(WorkerTimeout, match="startup"):
        await _supervise(child("import time; time.sleep(60)"),
                         execution_seconds=5, startup_seconds=0.2)


@pytest.mark.asyncio
async def test_supervisor_execution_timeout():
    with pytest.raises(WorkerTimeout, match="execution"):
        await _supervise(child(READY_CODE + "time.sleep(60)"),
                         execution_seconds=0.2, startup_seconds=5)


@pytest.mark.asyncio
async def test_supervisor_crash():
    with pytest.raises(WorkerError, match="unsuccessfully"):
        await _supervise(child(READY_CODE + "sys.exit(7)"),
                         execution_seconds=5, startup_seconds=5)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="POSIX process existence check")
async def test_cancel_kills_and_reaps_child(tmp_path):
    pid_file = tmp_path / "pid"
    code = (
        "import os,sys,time; from pathlib import Path; "
        f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        "print('ROUTEPILOT_READY',flush=True); sys.stdin.read(1); time.sleep(60)"
    )
    task = asyncio.create_task(_supervise(
        child(code), execution_seconds=60, startup_seconds=10,
    ))
    try:
        for _ in range(500):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.02)
        assert pid_file.exists()
        pid = int(pid_file.read_text())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_cancel_at_readiness_completion_is_not_lost(monkeypatch):
    """Force the readiness/cancellation race without subprocess scheduling luck."""
    from app.services import solver_worker as worker

    class FakeProcess:
        returncode = None
        killed = False
        reaped = False

        @property
        def stdout(self):
            return self

        async def readline(self):
            # Schedule cancellation before the readiness result wakes the
            # supervisor. Python 3.11 wait_for could lose this cancellation.
            asyncio.get_running_loop().call_soon(task.cancel)
            return worker.READY

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def communicate(self, data=None):
            if data is not None:
                await asyncio.Event().wait()
            else:
                self.reaped = True
            return b"", b""

    proc = FakeProcess()

    async def launch(*args, **kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    task = asyncio.create_task(worker._supervise(
        ["unused"], startup_seconds=2, execution_seconds=0.2,
    ))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.killed and proc.reaped


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "isolated.db"))
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE", "isolated")
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    with TestClient(app) as c:
        yield c


def request_payload(overflow=False):
    return {
        "depot": {"lat": 48.13, "lon": 11.57},
        "vehicles": [{"id": "V1", "capacity": 5 if overflow else 30}],
        "orders": [
            {"id": "A", "lat": 48.14, "lon": 11.58, "demand": 4},
            {"id": "B", "lat": 48.15, "lon": 11.59, "demand": 4},
        ],
        "solver_config": {"max_iterations": 2, "time_limit_seconds": 15},
    }


@pytest.mark.parametrize("overflow", [False, True])
def test_isolated_real_api_persists_complete_result(client, overflow):
    response = client.post("/api/v1/optimize", json=request_payload(overflow))
    assert response.status_code == 200, response.text
    data = response.json()
    perf = data["performance"]
    assert perf["solver_mode"] == "isolated"
    assert perf["worker_startup_ms"] >= 0
    assert perf["worker_active_ms"] >= 0
    assert perf["solver_wall_ms"] >= perf["worker_startup_ms"] + perf["worker_active_ms"]
    assert perf["pipeline_ms"] >= perf["solver_wall_ms"]
    served = [s for r in data["routes"] if r["dispatchable"] for s in r["stop_ids"]]
    missed = [o["id"] for o in data["unassigned_orders"]]
    assert sorted(served + missed) == ["A", "B"]
    assert data["served_routes_feasible"]
    assert len(missed) == int(overflow)
    assert data["feasible"] is not overflow
    history = client.get("/api/v1/runs").json()
    assert len(history) == 1


@pytest.mark.parametrize("error,expected", [
    (WorkerTimeout("deadline"), 504),
    (WorkerError("failure"), 503),
])
def test_failed_worker_never_persists_run(client, monkeypatch, error, expected):
    async def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(routes, "run_isolated", fail)
    result = client.post("/api/v1/optimize", json=request_payload())
    assert result.status_code == expected
    assert client.get("/api/v1/runs").json() == []


@pytest.mark.asyncio
async def test_local_admission_limit(monkeypatch):
    from app.services import solver_worker as worker
    entered = asyncio.Event()
    release = asyncio.Event()
    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        raise WorkerError("test worker ended")
    monkeypatch.setattr(worker, "_supervise", blocked)
    a = asyncio.create_task(worker.run_isolated("fixed", (), {}, execution_seconds=1))
    b = asyncio.create_task(worker.run_isolated("fixed", (), {}, execution_seconds=1))
    try:
        await entered.wait()
        await asyncio.sleep(0)
        with pytest.raises(worker.WorkerBusy):
            await worker.run_isolated("fixed", (), {}, execution_seconds=1)
    finally:
        release.set()
        results = await asyncio.gather(a, b, return_exceptions=True)
    assert all(isinstance(result, WorkerError) for result in results)
    # Slot is reusable after worker errors.
    with pytest.raises(WorkerError, match="test worker ended"):
        await worker.run_isolated("fixed", (), {}, execution_seconds=1)
