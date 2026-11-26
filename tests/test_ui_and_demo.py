"""Step 6 dashboard and deterministic Munich demonstration contract tests."""
import math

from fastapi.testclient import TestClient

from app.main import app


def test_dashboard_served_and_contains_workflows():
    with TestClient(app) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    html = response.text
    for item in ("maplibre", "dict={de:", "en:{", "parseCSV", "uploadCSV", "exportManifests", "saveCSV"):
        assert item in html


def test_demo_contract_and_determinism():
    with TestClient(app) as client:
        response = client.get("/api/v1/demo-scenario")
        again = client.get("/api/v1/demo-scenario")
    assert response.status_code == 200
    assert response.json() == again.json()
    demo = response.json()
    assert demo["depot"]["lat"] == 48.1351
    assert "München" in demo["depot"]["address"]
    assert len(demo["vehicles"]) == 4
    assert sorted(x["capacity"] for x in demo["vehicles"]) == [85, 85, 140, 140]
    assert len(demo["orders"]) == 60
    assert len({o["id"] for o in demo["orders"]}) == 60
    assert all(48.08 < o["lat"] < 48.19 and 11.42 < o["lon"] < 11.66 for o in demo["orders"])
    assert all(3 <= o["demand"] <= 14 for o in demo["orders"])
    assert sum(x["demand"] for x in demo["orders"]) <= sum(v["capacity"] for v in demo["vehicles"])
    assert demo["solver_config"]["enforce_arbzg_breaks"] is True


def test_demo_optimization_end_to_end():
    with TestClient(app) as client:
        demo = client.get("/api/v1/demo-scenario").json()
        response = client.post("/api/v1/optimize", json=demo)
    assert response.status_code == 200, response.text
    plan = response.json()
    perf = plan["performance"]
    assert perf["solver_mode"] == "thread"
    assert perf["worker_startup_ms"] is None and perf["worker_active_ms"] is None
    assert perf["pipeline_ms"] >= sum(perf[key] for key in ("matrix_ms","solver_wall_ms","route_details_ms","geometry_ms"))
    assert plan["feasible"] is True, plan["warnings"]
    assert plan["savings_percent"] > 0
    assert all(route["vehicle_id"] != "UNASSIGNED" for route in plan["routes"])
    actual = [stop["id"] for route in plan["routes"] for stop in route["stops_detail"]]
    assert len(actual) == 60
    assert set(actual) == {o["id"] for o in demo["orders"]}
    for route in plan["routes"]:
        stops = route["stops_detail"]
        assert route["stop_ids"] == [stop["id"] for stop in stops]
        assert [stop["sequence"] for stop in stops] == list(range(1, len(stops) + 1))
        assert math.isclose(sum(s["demand"] for s in stops), route["total_load"], abs_tol=1e-5)
        assert math.isclose(route["driving_seconds"] + route["service_seconds"] + route["waiting_seconds"] + route["break_seconds"],route["total_duration_seconds"],abs_tol=1e-4)
        for s in stops:
            assert s["arrival_seconds"] <= s["start_service_seconds"] <= s["departure_seconds"]
            assert math.isclose(s["wait_seconds"],s["start_service_seconds"]-s["arrival_seconds"],abs_tol=1e-5)
