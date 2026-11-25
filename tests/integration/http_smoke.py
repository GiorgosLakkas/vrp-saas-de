"""Real HTTP smoke test for a disposable RoutePilot Docker stack.

Never point this at a customer installation. Credentials are provisioned in
the test database and never printed. Report contains only synthetic metrics.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import time
from pathlib import Path

import httpx

COMPOSE = ["docker", "compose", "-f", "docker-compose.yml", "-f", "tests/integration/compose.yml", "--profile", "routing"]


def operator(*args):
    proc = subprocess.run(
        [*COMPOSE, "exec", "-T", "api", "python", "-m", "app.services.auth", *args],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return proc.stdout.strip()


def credentials(name, role):
    org = operator("create-org", name)
    account = operator("create-account", org, role, "--role", role)
    output = operator("issue-key", account, "--days", "1").splitlines()
    return org, output[0].split(": ", 1)[1], output[1].split(": ", 1)[1]


def payload(name="fictional"):
    return {
        "scenario_name": name,
        "depot": {"lat": 48.135, "lon": 11.582},
        "vehicles": [{"id": "V1", "capacity": 30}],
        "orders": [
            {"id": "A", "lat": 48.137, "lon": 11.584, "demand": 3},
            {"id": "B", "lat": 48.133, "lon": 11.580, "demand": 2},
        ],
        "solver_config": {"max_iterations": 2, "time_limit_seconds": 15},
    }


def valid(body):
    assert body["matrix_source"] == "osrm", "Road matrix fallback"
    assert body["geometry_source"] == "osrm", "Geometry fallback"
    assert not body["warnings"], body["warnings"]
    assert body["feasible"] and body["served_orders_count"] == 2
    routes = [route for route in body["routes"] if route["dispatchable"]]
    assert sorted(stop for route in routes for stop in route["stop_ids"]) == ["A", "B"]
    assert all(route["total_load"] <= 30 and route["total_distance_km"] > 0 for route in routes)


async def ready(client):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            health = (await client.get("/health", timeout=3)).json()
            if health["solver_ready"] and health["osrm_connected"]:
                return
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        await asyncio.sleep(2)
    raise AssertionError("Solver/OSRM readiness did not succeed")


async def check(base):
    # Probe readiness, not just successful HTTP: both actual services needed.
    async with httpx.AsyncClient(base_url=base, timeout=65) as client:
        await ready(client)
        org_a, key_a, token_a = credentials("Synthetic A", "dispatcher")
        _, _, token_b = credentials("Synthetic B", "dispatcher")
        account_v = operator("create-account", org_a, "Read only", "--role", "viewer")
        token_v = operator("issue-key", account_v, "--days", "1").splitlines()[1].split(": ", 1)[1]
        ha, hb, hv = ({"Authorization": "Bearer " + token} for token in (token_a, token_b, token_v))
        assert (await client.get("/api/v1/runs")).status_code == 401
        assert (await client.post("/api/v1/optimize", json=payload(), headers=hv)).status_code == 403

        async def solve(i):
            started = time.perf_counter()
            response = await client.post("/api/v1/optimize", json=payload(f"synthetic-{i}"), headers=ha)
            elapsed = time.perf_counter() - started
            assert response.status_code == 200, response.text
            assert response.headers.get("Cache-Control") == "no-store"
            valid(response.json())
            return elapsed

        measurements = [await solve(0)]
        measurements.extend(await asyncio.gather(solve(1), solve(2)))
        history = (await client.get("/api/v1/runs", headers=ha)).json()
        assert len(history) == 3
        assert (await client.get("/api/v1/runs", headers=hb)).json() == []
        assert (await client.get("/api/v1/runs/" + str(history[0]["id"]), headers=hb)).status_code == 404

        # Guaranteed exhausted request budget (the API reserves 50ms).
        too_short = payload("must-not-persist")
        too_short["solver_config"]["time_limit_seconds"] = 0.01
        failure = await client.post("/api/v1/optimize", json=too_short, headers=ha)
        assert failure.status_code == 504, failure.text
        assert len((await client.get("/api/v1/runs", headers=ha)).json()) == 3
        measurements.append(await solve(3))

        started = time.perf_counter()
        job = await client.post("/api/v1/optimization-jobs", json=payload("async"), headers=ha)
        assert job.status_code == 202, job.text
        url = "/api/v1/optimization-jobs/" + job.json()["id"]
        assert (await client.get(url, headers=hb)).status_code == 404
        assert (await client.delete(url, headers=hb)).status_code == 404
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            snapshot = (await client.get(url, headers=ha)).json()
            if snapshot["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(.2)
        else:
            raise AssertionError("Async job did not terminate")
        assert snapshot["status"] == "succeeded", snapshot
        valid(snapshot["result"])
        async_elapsed = time.perf_counter() - started
        assert len((await client.get("/api/v1/runs", headers=ha)).json()) == 5
        # Both history and the completed job survive API restart.
        subprocess.run([*COMPOSE, "restart", "api"], check=True, timeout=90,
                       capture_output=True)
        async with httpx.AsyncClient(base_url=base, timeout=65) as restarted:
            await ready(restarted)
            assert len((await restarted.get("/api/v1/runs", headers=ha)).json()) == 5
            assert (await restarted.get(url, headers=ha)).json() == snapshot
            assert (await restarted.get(url, headers=hb)).status_code == 404
            assert any(j["id"] == snapshot["id"] for j in (await restarted.get("/api/v1/optimization-jobs", headers=ha)).json())
            assert (await restarted.get("/api/v1/runs", headers=hb)).json() == []
        operator("revoke-key", key_a)
        async with httpx.AsyncClient(base_url=base, timeout=10) as restarted:
            assert (await restarted.get("/api/v1/runs", headers=ha)).status_code == 401
        return {
            "network": "real HTTP to containerized Uvicorn",
            "database": "PostgreSQL 16",
            "routing": "real OSRM engine on fictional road graph",
            "worker_mode": "isolated",
            "successful_sync_requests": len(measurements),
            "sync_latencies_seconds": measurements,
            "median_sync_latency_seconds": statistics.median(measurements),
            "max_sync_latency_seconds": max(measurements),
            "concurrency_levels": [1, 2],
            "async_job_latency_seconds": async_elapsed,
            "exhausted_budget_status": failure.status_code,
            "tenant_and_role_checks": "passed",
            "revocation_check": "passed",
            "restart_history_and_durable_job_check": "passed",
            "limitations": "Tiny fictional graph, four sync requests, no capacity/SLA claim; exhausted budget is a pre-execution rejection, not an active worker kill.",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("reports/sprint11e/http-smoke.json"))
    args = parser.parse_args()
    report = asyncio.run(check("http://127.0.0.1:8000"))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
