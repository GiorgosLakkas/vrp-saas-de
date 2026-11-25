"""Business metrics must not mistake incomplete or repeated plans for savings."""
import json

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import auth, insights, planning


def response(**changes):
    result = {
        "feasible": True, "served_routes_feasible": True,
        "served_orders_count": 2, "unassigned_orders_count": 0,
        "unassigned_orders": [], "initial_distance_km": 100,
        "optimized_distance_km": 80, "served_distance_km": 80,
        "savings_percent": 20, "solve_time_ms": 40, "matrix_source": "osrm",
    }
    result.update(changes)
    return result


def row(result):
    return {"order_count": 2, "response_json": json.dumps(result)}


def test_distance_comparison_excludes_invalid_and_separates_sources():
    data = insights.summarize([
        row(response()), row(response(matrix_source="fallback")),
        row(response(initial_distance_km=10, optimized_distance_km=15, served_distance_km=15)),
        row(response(feasible=False)),
        row(response(served_orders_count=1, unassigned_orders_count=1, unassigned_orders=[{"id":"B"}])),
        row(response(initial_distance_km=0)),
        row(response(matrix_source="unknown")),
        row(response(served_distance_km=79)),
        row({"feasible": True}),
    ])
    assert data["attempts"] == 9
    assert data["fully_served_feasible"] == 6
    assert data["other_attempts"] == 2
    assert data["unknown_outcomes"] == 1
    assert data["comparison_excluded"] == 6
    osrm = data["matrix_groups"]["osrm"]
    assert osrm["count"] == 2
    assert osrm["distance_change_km"] == 15
    assert osrm["distance_change_percent"] == pytest.approx(15 / 110 * 100)
    assert data["matrix_groups"]["fallback"]["distance_change_km"] == 20
    assert data["median_solve_time_ms"] == 40


def test_empty_and_nonfinite_inputs():
    data = insights.summarize([])
    assert data["attempts"] == 0
    assert data["median_solve_time_ms"] is None
    assert data["matrix_groups"]["osrm"]["distance_change_percent"] is None
    for value in (float("nan"), float("inf"), -1, True, None):
        assert insights.classify(response(initial_distance_km=value), 2) is None


def test_authenticated_insights_tenant_and_local_isolation(monkeypatch, tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "insights.db"))
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    a, b = auth.create_organization("A"), auth.create_organization("B")
    def headers(org):
        account = auth.create_account(org, "Viewer", "viewer")
        _, token = auth.issue_key(account)
        return {"Authorization": "Bearer " + token}
    payload = {"orders":[{"id":"secret A"}, {"id":"secret B"}]}
    db.add_run("private scenario", payload, response(), organization_id=a)
    db.add_run("offline", payload, response(matrix_source="fallback"), organization_id=a)
    db.add_run("local", payload, response())
    db.add_profile("Private profile", {}, [], {}, organization_id=a)
    planning.create_scenario(a, "Private draft", {"orders":[]})
    with TestClient(app) as client:
        url = "/api/v1/insights"
        assert client.get(url).status_code == 401
        result = client.get(url, headers=headers(a))
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        data = result.json()
        assert data["attempts"] == 2 and data["saved_profiles"] == 1 and data["saved_scenarios"] == 1
        assert "secret" not in result.text and "private" not in result.text.lower()
        other = client.get(url, headers=headers(b)).json()
        assert other["attempts"] == other["saved_profiles"] == other["saved_scenarios"] == 0
        monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "local")
        local = client.get(url).json()
        assert local["attempts"] == 1 and local["saved_profiles"] == local["saved_scenarios"] == 0
