"""Sprint 10E: *in-process* ASGI concurrency benchmark for RoutePilot DE.

Usage (from the project root):
    python -m benchmarks.api_load --orders 20 \
      --concurrencies 1 2 4 --requests-per-level 8 \
      --solver-budget 0.25 --max-iterations 40 \
      --output-json reports/sprint10e/load.json \
      --output-csv reports/sprint10e/load.csv

This exercises actual FastAPI request validation, matrix fallback,
solver thread offloading, route serialization and SQLite persistence.
ASGITransport does NOT exercise uvicorn networking, OSRM, reverse-proxy
timeouts, process workers, tenant isolation, or production infrastructure.
All addresses are deterministic synthetic Munich-area coordinates; never
use real customer data for benchmark artifacts.

Concurrency is not a hard deadline: an in-flight Numba/HiGHS call cannot be
preempted by asyncio cancellation. Execute bigger tests under a separate
process/CI job timeout, not via unbounded public API traffic.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import math
import os
import platform
import statistics
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np

from benchmarks.run import _git_revision


@dataclass
class RequestObservation:
    concurrency: int
    request_index: int
    status_code: int | None
    latency_seconds: float
    valid_response: bool
    error: str | None
    reported_solve_seconds: float | None
    served_orders: int | None
    unassigned_orders: int | None


def synthetic_request(
    n_orders: int, *, seed: int, solver_budget: float,
    max_iterations: int, request_index: int = 0,
) -> dict:
    if not 2 <= n_orders <= 250:
        raise ValueError("API supports 2..250 orders in benchmark")
    if seed < 0 or not math.isfinite(solver_budget) or not 0 < solver_budget <= 60:
        raise ValueError("seed must be >= 0 and budget in (0,60]")
    if not 1 <= max_iterations <= 1_000_000:
        raise ValueError("invalid max_iterations")
    rng = np.random.default_rng(np.random.SeedSequence([seed, n_orders]))
    vehicles = min(30, max(2, math.ceil(n_orders / 10)))
    # Demand <= 4 units per order; plenty of total capacity.
    orders = [{
        "id": f"LOAD-{i+1:04d}",
        "lat": round(float(48.12 + rng.uniform(-0.023, 0.023)), 6),
        "lon": round(float(11.55 + rng.uniform(-0.04, 0.04)), 6),
        "demand": float(rng.integers(1, 5)),
        "service_seconds": 60.,
    } for i in range(n_orders)]
    return {
        "scenario_name": f"synthetic-load-{seed}-{n_orders}-{request_index}",
        "depot": {"lat": 48.1228, "lon": 11.5497},
        "vehicles": [{
            "id": f"TEST-VAN-{i+1:02d}", "capacity": 50.,
        } for i in range(vehicles)],
        "orders": orders,
        "solver_config": {
            "time_limit_seconds": solver_budget,
            "max_iterations": max_iterations,
        },
    }


def validate_response(request: dict, body: dict) -> None:
    """Verify response contract independently without trusting success=200."""
    if not isinstance(body, dict) or not isinstance(body.get("routes"), list):
        raise ValueError("response has no routes array")
    expected = {o["id"] for o in request["orders"]}
    capacities = {v["id"]: v["capacity"] for v in request["vehicles"]}
    assigned: list[str] = []
    placeholders: list[str] = []
    distance_km = 0.0
    for route in body["routes"]:
        ids = route.get("stop_ids", [])
        if not isinstance(ids, list):
            raise ValueError("route stop_ids not a list")
        if route.get("dispatchable", True):
            if route.get("vehicle_id") not in capacities:
                raise ValueError("dispatchable route without a real vehicle")
            assigned.extend(ids)
            distance_km += float(route["total_distance_km"])
            if body.get("served_routes_feasible"):
                if float(route["total_load"]) > capacities[route["vehicle_id"]] + 1e-6:
                    raise ValueError("dispatchable route exceeds capacity")
        else:
            if route.get("vehicle_id") != "UNASSIGNED":
                raise ValueError("placeholder marked non-dispatchable with wrong name")
            if route.get("navigation_urls") or route.get("geometry"):
                raise ValueError("unassigned orders have navigation/geometry")
            placeholders.extend(ids)
    unassigned = body.get("unassigned_orders", [])
    if not isinstance(unassigned, list):
        raise ValueError("missing unassigned_orders array")
    unassigned_ids = [x["id"] for x in unassigned]
    if (len(assigned) != len(set(assigned))
        or len(unassigned_ids) != len(set(unassigned_ids))
        or set(assigned) & set(unassigned_ids)
        or set(assigned) | set(unassigned_ids) != expected):
        raise ValueError("missing/duplicated customer across served and unserved")
    if sorted(placeholders) != sorted(unassigned_ids):
        raise ValueError("unassigned placeholder IDs differ from explicit unassigned list")
    if body.get("served_orders_count") != len(assigned):
        raise ValueError("served_orders_count disagrees with routes")
    if body.get("unassigned_orders_count") != len(unassigned):
        raise ValueError("unassigned_orders_count disagrees with routes")
    if bool(body.get("feasible")) != (
        bool(body.get("served_routes_feasible")) and not unassigned
    ):
        raise ValueError("overall feasibility indicator contradicts route status")
    if not math.isclose(
        float(body["served_distance_km"]), distance_km,
        rel_tol=1e-8, abs_tol=1e-5,
    ):
        raise ValueError("served distance disagrees with actual dispatchable routes")
    if not math.isfinite(float(body["solve_time_ms"])):
        raise ValueError("invalid reported solver runtime")


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    sorted_values = sorted(values)
    return sorted_values[math.ceil(fraction * len(values)) - 1]


async def measure_level(
    client: httpx.AsyncClient, *, n_orders: int, seed: int,
    concurrency: int, request_count: int, solver_budget: float,
    max_iterations: int,
) -> tuple[list[RequestObservation], float, int]:
    if concurrency < 1 or request_count < 1:
        raise ValueError("concurrency and request_count must be positive")
    semaphore = asyncio.Semaphore(concurrency)
    active = 0
    max_inflight = 0

    async def call(index: int) -> RequestObservation:
        nonlocal active, max_inflight
        req = synthetic_request(
            n_orders, seed=seed, solver_budget=solver_budget,
            max_iterations=max_iterations, request_index=index,
        )
        async with semaphore:
            active += 1
            max_inflight = max(max_inflight, active)
            started = time.perf_counter()
            try:
                response = await client.post("/api/v1/optimize", json=req)
                elapsed = time.perf_counter() - started
                if response.status_code != 200:
                    return RequestObservation(
                        concurrency, index, response.status_code,
                        elapsed, False,
                        "HTTP " + str(response.status_code) + ": " + response.text[:160],
                        None, None, None,
                    )
                body = response.json()
                try:
                    validate_response(req, body)
                except (ValueError, KeyError, TypeError, OverflowError) as exc:
                    return RequestObservation(
                        concurrency, index, 200, elapsed, False,
                        "Response validation: " + str(exc)[:160], None, None, None,
                    )
                return RequestObservation(
                    concurrency, index, 200, elapsed, True, None,
                    float(body["solve_time_ms"]) / 1000.,
                    body["served_orders_count"], body["unassigned_orders_count"],
                )
            except (httpx.HTTPError, RuntimeError, ValueError, TypeError) as exc:
                return RequestObservation(
                    concurrency, index, None,
                    time.perf_counter() - started, False,
                    type(exc).__name__ + ": " + str(exc)[:160],
                    None, None, None,
                )
            finally:
                active -= 1

    t0 = time.perf_counter()
    results = await asyncio.gather(*(call(index) for index in range(request_count)))
    return results, time.perf_counter() - t0, max_inflight


def summarize_level(
    records: list[RequestObservation], elapsed: float, max_inflight: int,
) -> dict:
    if not records or not math.isfinite(elapsed) or elapsed <= 0:
        raise ValueError("invalid load batch")
    valid = [r for r in records if r.valid_response]
    latency = [r.latency_seconds for r in records]
    solves = [r.reported_solve_seconds for r in valid
              if r.reported_solve_seconds is not None]
    return {
        "concurrency": records[0].concurrency,
        "attempts": len(records),
        "valid_responses": len(valid),
        "failed_responses": len(records) - len(valid),
        "http_status_counts": dict(Counter(
            "exception" if r.status_code is None else str(r.status_code)
            for r in records
        )),
        "max_inflight_requests": max_inflight,
        "elapsed_seconds": elapsed,
        "throughput_requests_per_second": len(records) / elapsed,
        "p50_latency_seconds": statistics.median(latency),
        "p95_latency_seconds": _percentile(latency, .95),
        "p99_latency_seconds": _percentile(latency, .99),
        "max_latency_seconds": max(latency),
        "p50_reported_solve_seconds_valid_only": (
            statistics.median(solves) if solves else None
        ),
        "fully_served_valid_responses": sum(
            r.unassigned_orders == 0 for r in valid
        ),
    }


async def run_load(
    *, orders: int, seed: int, levels: list[int],
    requests_per_level: int, solver_budget: float,
    max_iterations: int,
) -> dict:
    if not levels or any(c < 1 or c > 16 for c in levels):
        raise ValueError("concurrencies must be 1..16")
    if requests_per_level < 1 or requests_per_level > 200:
        raise ValueError("requests_per_level must be 1..200")
    # No real DB, no live OSRM, no external API calls.
    with tempfile.TemporaryDirectory(prefix="routepilot-api-load-") as folder:
        old_db = os.environ.get("DATABASE_PATH")
        old_osrm = os.environ.get("OSRM_BASE_URL")
        os.environ["DATABASE_PATH"] = str(Path(folder) / "benchmark-only.db")
        os.environ["OSRM_BASE_URL"] = ""
        try:
            from app.main import app
            t_start = time.perf_counter()
            async with app.router.lifespan_context(app):
                startup = time.perf_counter() - t_start
                transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
                data: list[RequestObservation] = []
                summary: list[dict] = []
                async with httpx.AsyncClient(transport=transport, base_url="http://load-test.local") as client:
                    for level in levels:
                        records, elapsed, peak = await measure_level(
                            client, n_orders=orders, seed=seed,
                            concurrency=level, request_count=requests_per_level,
                            solver_budget=solver_budget,
                            max_iterations=max_iterations,
                        )
                        data.extend(records)
                        summary.append(summarize_level(records, elapsed, peak))
            return {
                "schema_version": 1,
                "metadata": {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "revision": _git_revision(),
                    "platform": platform.platform(),
                    "python_version": platform.python_version(),
                    "transport": "httpx_ASGITransport_in_process_no_network",
                    "matrix_source": "offline_synthetic_munich_coordinates_haversine_fallback",
                    "persistence": "isolated_ephemeral_SQLite",
                    "orders_per_request": orders, "seed": seed,
                    "requests_per_level": requests_per_level,
                    "requested_concurrencies": levels,
                    "solver_budget_seconds": solver_budget,
                    "max_iterations": max_iterations,
                    "startup_warmup_seconds": startup,
                    "limitations": [
                        "No uvicorn, proxy, TLS, live OSRM or distributed deployment",
                        "Async request completion is not hard timeout enforcement",
                        "Latency includes request validation, geometry fallback and SQLite",
                        "Concurrent runs share one process; hardware and JIT effects vary",
                        "No production load capacity, SLA or tenant isolation demonstrated",
                    ],
                },
                "summary": summary,
                "requests": [asdict(x) for x in data],
            }
        finally:
            if old_db is None:
                os.environ.pop("DATABASE_PATH", None)
            else:
                os.environ["DATABASE_PATH"] = old_db
            if old_osrm is None:
                os.environ.pop("OSRM_BASE_URL", None)
            else:
                os.environ["OSRM_BASE_URL"] = old_osrm


def save_report(report: dict, json_path: Path, csv_path: Path) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, allow_nan=False, indent=2) + "\n", encoding="utf-8")
    fields = list(RequestObservation.__dataclass_fields__)
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(report["requests"])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--orders", type=int, default=20)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--concurrencies", type=int, nargs="+", default=[1, 2, 4])
    p.add_argument("--requests-per-level", type=int, default=8)
    p.add_argument("--solver-budget", type=float, default=0.25)
    p.add_argument("--max-iterations", type=int, default=40)
    p.add_argument("--output-json", type=Path, default=Path("reports/sprint10e/api-load.json"))
    p.add_argument("--output-csv", type=Path, default=Path("reports/sprint10e/api-load.csv"))
    p.add_argument("--fail-on-errors", action="store_true")
    args = p.parse_args(argv)
    if (not 2 <= args.orders <= 250 or args.seed < 0
        or not args.concurrencies or any(not 1 <= c <= 16 for c in args.concurrencies)
        or not 1 <= args.requests_per_level <= 200
        or len(args.concurrencies) * args.requests_per_level > 200
        or not 0 < args.solver_budget <= 60
        or not math.isfinite(args.solver_budget)
        or not 1 <= args.max_iterations <= 1_000_000):
        p.error("Invalid load parameters (max 200 requests; concurrency <=16)")
    report = asyncio.run(run_load(
        orders=args.orders, seed=args.seed, levels=args.concurrencies,
        requests_per_level=args.requests_per_level, solver_budget=args.solver_budget,
        max_iterations=args.max_iterations,
    ))
    save_report(report, args.output_json, args.output_csv)
    for item in report["summary"]:
        print(
            f"concurrency={item['concurrency']} attempts={item['attempts']} "
            f"valid={item['valid_responses']} failed={item['failed_responses']} "
            f"p95={item['p95_latency_seconds']:.4f}s "
            f"throughput={item['throughput_requests_per_second']:.2f}rps",
            flush=True,
        )
    return 1 if args.fail_on_errors and any(
        row["failed_responses"] for row in report["summary"]
    ) else 0


if __name__ == "__main__":
    raise SystemExit(main())
