"""Sprint 8: SQLite, live health probes, navigation continuity and legal UI."""
from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app, probe_osrm
from app.services.navigation import google_maps_leg_urls

HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
ROOT = HTML.parents[2]


@pytest.fixture
def isolated_db(monkeypatch, tmp_path):
    """Every test gets a clean file and must not touch real customer runs."""
    path = tmp_path / "routepilot.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    return path


def _demo(client):
    return client.get("/api/v1/demo-scenario").json()


def test_profile_crud_persists_between_connections(isolated_db):
    with TestClient(app) as client:
        assert client.get("/api/v1/profiles").json() == []
        demo = _demo(client)
        payload = {
            "name": "München Hauptdepot (4 Sprinter/Caddy)",
            "depot": demo["depot"],
            "vehicles": demo["vehicles"],
            "solver_config": demo["solver_config"],
        }
        created = client.post("/api/v1/profiles", json=payload)
        assert created.status_code == 201, created.text
        item = created.json()
        assert item["id"] > 0
        assert item["name"] == payload["name"]
        assert item["solver_config"]["enforce_arbzg_breaks"] is True
        assert item["depot"] == payload["depot"]
        assert item["vehicles"] == payload["vehicles"]
        assert isolated_db.is_file()
        rows = client.get("/api/v1/profiles").json()
        assert rows == [item]
        # Calling storage through a second SQLite connection must preserve it.
        assert db.list_profiles() == [item]
        assert client.delete(f"/api/v1/profiles/{item['id']}").status_code == 204
        assert client.get("/api/v1/profiles").json() == []
        assert client.delete(f"/api/v1/profiles/{item['id']}").status_code == 404


def test_profile_validation(isolated_db):
    with TestClient(app) as client:
        demo = _demo(client)
        payload = {"name": "  ", "depot": demo["depot"],
                   "vehicles": demo["vehicles"], "solver_config": demo["solver_config"]}
        assert client.post("/api/v1/profiles", json=payload).status_code == 422
        payload["name"] = "duplicated IDs"
        payload["vehicles"] = [demo["vehicles"][0]] * 2
        assert client.post("/api/v1/profiles", json=payload).status_code == 422


def test_optimization_run_saved_and_restorable(isolated_db):
    with TestClient(app) as client:
        request = _demo(client)
        request["scenario_name"] = "Montag 16.11."
        request["orders"] = request["orders"][:3]
        request["solver_config"]["time_limit_seconds"] = 1.0
        response = client.post("/api/v1/optimize", json=request)
        assert response.status_code == 200, response.text
        plan = response.json()
        assert plan["routes"]
        assert all(r["navigation_urls"] for r in plan["routes"])
        history = client.get("/api/v1/runs").json()
        assert len(history) == 1
        assert history[0]["scenario_name"] == "Montag 16.11."
        assert history[0]["order_count"] == 3
        assert history[0]["optimized_distance_km"] == plan["optimized_distance_km"]
        run = client.get(f"/api/v1/runs/{history[0]['id']}").json()
        assert run["request"]["orders"] == request["orders"]
        assert run["request"]["scenario_name"] == "Montag 16.11."
        assert run["response"] == plan
        assert db.get_run(history[0]["id"])["response"] == plan
        assert client.get("/api/v1/runs/999999").status_code == 404


def test_recent_history_retains_25_and_full_json(isolated_db):
    request = {"orders": [{"id": "A"}]}
    response = {
        "initial_distance_km": 10.0, "optimized_distance_km": 7.0,
        "savings_percent": 30.0, "feasible": True, "routes": [],
    }
    for i in range(30):
        db.add_run(f"Route {i}", request, response)
    summaries = db.list_runs()
    assert len(summaries) == 25
    assert summaries[0]["scenario_name"] == "Route 29"
    assert summaries[-1]["scenario_name"] == "Route 5"
    assert db.get_run(summaries[0]["id"])["response"] == response
    assert db.get_run(1) is None
    # New connection, same disk file, same retained data.
    assert len(db.list_runs()) == 25


def test_health_offline_without_osrm_url(monkeypatch):
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    with TestClient(app) as client:
        health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["osrm_connected"] is False
    assert health["osrm_url"] == ""


def test_health_endpoint_reports_configured_osrm(monkeypatch):
    import importlib
    module = importlib.import_module("app.main")
    monkeypatch.setenv("OSRM_BASE_URL", "http://osrm:5000")

    async def live_probe(url):
        assert url == "http://osrm:5000"
        return True

    monkeypatch.setattr(module, "probe_osrm", live_probe)
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["osrm_connected"] is True
    assert response.json()["osrm_url"] == "http://osrm:5000"


@pytest.mark.asyncio
async def test_health_probe_uses_300ms_timeout_and_real_osrm_json(monkeypatch):
    import app.main as module
    calls = []

    class MockClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params):
            assert "/nearest/v1/driving/" in url
            assert params == {"number": 1}
            return httpx.Response(200, json={"code": "Ok", "waypoints": [{}]}, request=httpx.Request("GET", url, params=params))

    monkeypatch.setattr(module.httpx, "AsyncClient", MockClient)
    assert await probe_osrm("http://osrm.test:5000") is True
    assert calls[0]["timeout"].read == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_osrm_probe_rejects_failed_service(monkeypatch):
    import app.main as module

    class MockClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, params):
            return httpx.Response(200, json={"code": "NoRoute"}, request=httpx.Request("GET", url, params=params))

    monkeypatch.setattr(module.httpx, "AsyncClient", MockClient)
    assert await probe_osrm("http://osrm.test:5000") is False


def _parsed_url(url):
    parts = urlsplit(url)
    assert parts.scheme == "https" and parts.netloc == "www.google.com"
    assert parts.path == "/maps/dir/"
    query = parse_qs(parts.query)
    assert query["api"] == ["1"]
    assert query["travelmode"] == ["driving"]
    return {k: v[0] for k, v in query.items()}


def test_driver_navigation_mobile_chunking_preserves_order_and_return():
    depot = (48.1351, 11.582)
    stops = [(48.1 + i * .0001, 11.4 + i * .001) for i in range(13)]
    links = google_maps_leg_urls(depot, stops)
    assert len(links) > 2
    full_path = []
    for i, link in enumerate(links):
        params = _parsed_url(link)
        waypoints = params.get("waypoints", "").split("|") if "waypoints" in params else []
        assert len(waypoints) <= 3  # works on mobile browsers, not just desktop
        if i == 0:
            full_path.append(params["origin"])
        else:
            assert params["origin"] == full_path[-1]
        full_path.extend(waypoints)
        full_path.append(params["destination"])

    point = lambda p: f"{p[0]:.6f},{p[1]:.6f}"
    assert full_path == [point(depot), *map(point, stops), point(depot)]
    assert len(links) == len(set(links))
    assert all(len(url) < 2048 for url in links)


def test_driver_navigation_desktop_nine_waypoint_cap_and_no_stops():
    depot = (48.1, 11.5)
    stops = [(48.1 + i * .001, 11.5) for i in range(9)]
    assert len(google_maps_leg_urls(depot, stops, max_waypoints=9)) == 1
    assert len(google_maps_leg_urls(depot, stops + [(48.2, 11.5)],
                                    max_waypoints=9)) == 2
    assert google_maps_leg_urls(depot, []) == []
    for bad in (0, 10):
        with pytest.raises(ValueError):
            google_maps_leg_urls(depot, stops, max_waypoints=bad)


def test_ui_has_i18n_persistence_and_legal_elements():
    html = HTML.read_text(encoding="utf-8")
    for token in (
        'id="profileSelect"', 'id="saveProfile"', 'id="deleteProfile"',
        'id="openHistory"', 'id="historyDialog"', 'id="infoDialog"',
        'data-modal="imprint"', 'data-modal="privacy"',
        'id="footerUsage"', 'id="subscriptionSummary"', 'id="backendHealth"',
        'id="footerHelp"', 'id="helpDialog"', 'id="contactSupport"',
        'id="supportReport"', 'id="copySupport"',
        "/api/v1/profiles", "/api/v1/runs",
        "navigation_urls", "data-copy-leg", "'navigation_url'",
        "[PLATZHALTER", "window.print()",
    ):
        assert token in html, token
    # Sprint 14D replaces speculative pricing and the placeholder contact flow.
    assert 'data-modal="plans"' not in html
    assert 'id="betaRequest"' not in html
    assert "€79" not in html and "€179" not in html
    assert "$(\'footerUsage\').onclick=showInsights" in html
    assert "$(\'footerHelp\').onclick=showHelp" in html


def test_script_and_compose_share_osrm_data_mount():
    script = (ROOT / "scripts" / "setup_osrm.sh").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    assert script.startswith("#!/usr/bin/env bash")
    assert "oberbayern-latest.osm.pbf" in script
    assert "bayern-latest.osm.pbf" in script
    assert "./osrm-data:/data" in compose
    assert "routepilot.osrm" in compose
    assert "osrm-extract" in compose
    assert "osrm-partition" in compose
    assert "osrm-customize" in compose
