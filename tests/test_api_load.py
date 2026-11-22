"""Sprint 10E API concurrency benchmark contract and offline smoke tests."""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import pytest

from benchmarks.api_load import (
    _percentile,
    run_load,
    save_report,
    summarize_level,
    synthetic_request,
    validate_response,
)


def test_load_request_is_deterministic_and_respects_api_limits():
    one = synthetic_request(20, seed=42, solver_budget=.25, max_iterations=10)
    two = synthetic_request(20, seed=42, solver_budget=.25, max_iterations=10)
    assert one == two
    assert len(one["orders"]) == 20
    assert sum(x["demand"] for x in one["orders"]) <= sum(
        x["capacity"] for x in one["vehicles"]
    )
    assert len({x["id"] for x in one["orders"]}) == 20
    with pytest.raises(ValueError):
        synthetic_request(251, seed=42, solver_budget=.25, max_iterations=10)


def _valid_body(request):
    ids = [o["id"] for o in request["orders"]]
    return {
        "routes": [{
            "vehicle_id": request["vehicles"][0]["id"],
            "stop_ids": ids,
            "dispatchable": True,
            "total_distance_km": 2.,
            "total_load": float(sum(o["demand"] for o in request["orders"])),
        }],
        "unassigned_orders": [],
        "served_routes_feasible": False,
        "feasible": False,
        "served_orders_count": len(ids),
        "unassigned_orders_count": 0,
        "served_distance_km": 2.,
        "solve_time_ms": 10.,
    }


def test_integrity_checker_rejects_lost_or_duplicate_customers():
    req = synthetic_request(8, seed=0, solver_budget=.1, max_iterations=2)
    body = _valid_body(req)
    validate_response(req, body)
    broken = deepcopy(body)
    broken["routes"][0]["stop_ids"].append(broken["routes"][0]["stop_ids"][0])
    with pytest.raises(ValueError, match="missing/duplicated"):
        validate_response(req, broken)
    broken = deepcopy(body)
    broken["routes"][0]["stop_ids"].pop()
    with pytest.raises(ValueError, match="missing/duplicated"):
        validate_response(req, broken)
    broken = deepcopy(body)
    broken["feasible"] = True
    with pytest.raises(ValueError, match="feasibility"):
        validate_response(req, broken)


def test_integrity_checker_rejects_phantom_driver_navigation():
    req = synthetic_request(8, seed=0, solver_budget=.1, max_iterations=2)
    body = _valid_body(req)
    body["routes"] = [{
        "vehicle_id": "UNASSIGNED",
        "stop_ids": body["routes"][0]["stop_ids"],
        "dispatchable": False,
        "navigation_urls": ["https://example.com/route"],
    }]
    body["unassigned_orders"] = [{"id": o["id"]} for o in req["orders"]]
    body["served_orders_count"] = 0
    body["unassigned_orders_count"] = len(req["orders"])
    body["served_distance_km"] = 0.
    with pytest.raises(ValueError, match="navigation"):
        validate_response(req, body)


def test_nearest_rank_tail_percentile_is_labelled():
    assert _percentile([1., 2., 3., 4.], .95) == 4.
    assert _percentile([], .95) is None


def test_actual_in_process_concurrency_and_isolated_sqlite(tmp_path, monkeypatch):
    fake_original = str(tmp_path / "existing-user-database.db")
    monkeypatch.setenv("DATABASE_PATH", fake_original)
    report = asyncio.run(run_load(
        orders=8, seed=7, levels=[1, 2], requests_per_level=2,
        solver_budget=.1, max_iterations=10,
    ))
    assert report["metadata"]["transport"] == "httpx_ASGITransport_in_process_no_network"
    assert len(report["requests"]) == 4
    assert len(report["summary"]) == 2
    assert all(row["attempts"] == 2 for row in report["summary"])
    assert all(row["valid_responses"] == 2 for row in report["summary"])
    assert all(row["failed_responses"] == 0 for row in report["summary"])
    assert all(row["p95_latency_seconds"] > 0 for row in report["summary"])
    assert report["summary"][1]["max_inflight_requests"] == 2
    assert all(x["valid_response"] for x in report["requests"])
    assert not (tmp_path / "existing-user-database.db").exists()
    assert str(fake_original) == __import__("os").environ["DATABASE_PATH"]
    json_file = tmp_path / "reports" / "load.json"
    csv_file = tmp_path / "reports" / "load.csv"
    save_report(report, json_file, csv_file)
    payload = json.loads(json_file.read_text())
    assert len(payload["requests"]) == 4
    assert len(csv_file.read_text().splitlines()) == 5
