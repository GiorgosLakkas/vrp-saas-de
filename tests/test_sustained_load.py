"""Load harness reporting and independent response checks (no network)."""
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def load(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent/"integration"))
    return importlib.import_module("sustained_load")


def test_workload_is_deterministic_and_within_limits(load):
    request=load.make_request("bavaria",250,42,0,30,40)
    assert request==load.make_request("bavaria",250,42,0,30,40)
    assert request!=load.make_request("bavaria",250,42,1,30,40)
    assert len(request["orders"])==250 and len(request["vehicles"])<=30
    assert sum(o["demand"] for o in request["orders"])<=sum(v["capacity"] for v in request["vehicles"])
    fixture=load.make_request("fictional",24,42,0,15,40)
    assert len({(o["lat"],o["lon"]) for o in fixture["orders"]})==24
    with pytest.raises(ValueError):
        load.make_request("fictional",25,42,0,15,40)


def test_result_contract_and_reporting(load):
    request=load.make_request("fictional",2,42,0,15,40)
    orders=request["orders"]
    route={"vehicle_id":"V0","dispatchable":True,"stop_ids":[o["id"] for o in orders],
           "total_load":sum(o["demand"] for o in orders),"total_distance_km":2.0}
    body={"routes":[route],"unassigned_orders":[],"served_orders_count":2,
          "unassigned_orders_count":0,"served_routes_feasible":True,"feasible":True,
          "served_distance_km":2.0,"solve_time_ms":200,"matrix_source":"osrm",
          "geometry_source":"osrm","warnings":[]}
    result=load.inspect_result(request,body)
    assert result["road_only"] and result["fully_feasible"]
    body["warnings"]=[load.BREAK_REVIEW_ADVISORY]
    advisory=load.inspect_result(request,body)
    assert not advisory["road_only"] and advisory["road_with_break_review"]
    route["break_events_truncated"]=True
    assert not load.inspect_result(request,body)["road_with_break_review"]
    route["break_events_truncated"]=False
    body["warnings"]=["patched pairs",load.BREAK_REVIEW_ADVISORY]
    assert not load.inspect_result(request,body)["road_only"]
    assert not load.inspect_result(request,body)["road_with_break_review"]
    route["stop_ids"]=[orders[0]["id"]]*2
    with pytest.raises(ValueError):
        load.inspect_result(request,body)
    summary=load.summarize([{"outcome":"valid","status":202,"seconds":4,**result},
                            {"outcome":"rejected","status":503,"seconds":0.1}],5)
    assert summary["attempts"]==2 and summary["valid"]==1
    assert summary["p95_valid_seconds"]==4
    assert summary["outcomes"]["rejected"]==1
    assert summary["http_statuses"]["503"]==1
    assert load.mib("1GiB")==1024
    assert load.mib("1048576B")==1


def test_unmarked_stack_refused_before_contact(load,monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME","customer-production")
    monkeypatch.setattr(load,"checked",lambda *a:pytest.fail("Must reject before Docker"))
    with pytest.raises(RuntimeError):
        load.verify_stack()


def test_phase_and_queue_metrics(load):
    perf = {name: 10.0 for name in load.PHASES}
    perf["solver_mode"] = "isolated"
    assert load.performance_metrics({"performance": perf}) == perf
    assert load.performance_metrics({}) is None
    for bad in (float("nan"), float("inf"), -1, True, None):
        with pytest.raises(ValueError):
            load.performance_metrics({"performance": {**perf, "matrix_ms": bad}})
    thread = {**perf, "solver_mode": "thread", "worker_startup_ms": None, "worker_active_ms": None}
    assert load.performance_metrics({"performance": thread}) == thread
    snapshot = {"created_at": "2026-11-01T12:00:00+00:00",
                "started_at": "2026-11-01T12:00:01+00:00",
                "finished_at": "2026-11-01T12:00:04+00:00"}
    assert load.queue_metrics(snapshot) == {"queue_ms": 1000, "job_wall_ms": 3000}
    with pytest.raises(ValueError):
        load.queue_metrics({**snapshot, "finished_at": snapshot["created_at"]})


def test_heuristic_baseline_only_for_feasible(load):
    req=load.make_request("bavaria",2,42,0,15,40)
    orders=req["orders"]
    route={"vehicle_id":"V0","dispatchable":True,"stop_ids":[o["id"] for o in orders],
           "total_load":sum(o["demand"] for o in orders),"total_distance_km":8.0}
    body={"routes":[route],"unassigned_orders":[],"served_orders_count":2,
          "unassigned_orders_count":0,"served_routes_feasible":True,"feasible":True,
          "served_distance_km":8.0,"initial_distance_km":10.0,"solve_time_ms":200,
          "matrix_source":"osrm","geometry_source":"osrm","warnings":[]}
    assert load.inspect_result(req,body)["heuristic_comparison"]["distance_change_percent"] == 20
    body["served_routes_feasible"]=body["feasible"]=False
    assert load.inspect_result(req,body)["heuristic_comparison"] is None
