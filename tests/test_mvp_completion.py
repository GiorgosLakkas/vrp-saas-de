"""MVP regression checks: geometry, address CSV support and request caps."""
import asyncio
import json
import re
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.geocoding import geocode_address
from app.services.osrm import fetch_route_geometry, fetch_route_geometry_ex

HTML = Path(__file__).resolve().parents[1] / "app/static/index.html"


class I18nTags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.keys = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name in {"data-i18n", "data-i18n-placeholder", "data-i18n-title", "data-i18n-aria"} and value:
                self.keys.add(value)


def _dictionary_keys(source, locale):
    # Translation dictionary is structured as a single line of de/en objects.
    line = next(x for x in source.splitlines() if x.startswith("const dict={de:"))
    if locale == "de":
        sub = line.split("const dict={de:{", 1)[1].split("},en:{", 1)[0]
    else:
        sub = line.split("},en:{", 1)[1].rsplit("}};", 1)[0]
    return set(re.findall(r"(?:^|,)([A-Za-z][A-Za-z_0-9]*):", sub))


def test_translation_dictionary_parity_and_static_labels():
    html = HTML.read_text(encoding="utf-8")
    tags = I18nTags()
    tags.feed(html)
    de, en = _dictionary_keys(html, "de"), _dictionary_keys(html, "en")
    assert de == en, f"DE only: {de-en}; EN only: {en-de}"
    assert tags.keys <= de, f"missing static translations: {tags.keys-de}"
    for token in ("geometryOsrm", "geometryFallback", "capacityDemand", "geocoding", "backendOnline", "print"):
        assert token in de


def test_dashboard_interactions_exist():
    html = HTML.read_text(encoding="utf-8")
    for token in (
        "localStorage.setItem('routepilot_language',lang)",
        "if(result)showResult()",
        'id="orderSearch"', 'id="printManifests"', "window.print()",
        "/api/v1/geocode-orders", "/api/v1/evaluate-routes",
        "route.geometry?.length", "function focusStop(", "function editRoute(",
        "geometry_source", "capacityIndicator",
    ):
        assert token in html


@pytest.mark.asyncio
async def test_osrm_geometry_success_with_mock():
    def handler(request):
        assert request.url.path.startswith("/route/v1/driving/")
        assert request.url.params["overview"] == "full"
        assert request.url.params["geometries"] == "geojson"
        return httpx.Response(200, json={
            "code": "Ok",
            "routes": [{"geometry": {"coordinates": [[11.5, 48.1], [11.52, 48.12], [11.6, 48.2]]}}],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        coords, source = await fetch_route_geometry_ex(
            [(11.5, 48.1), (11.6, 48.2)], "https://osrm.test", client=client
        )
    assert source == "osrm"
    assert coords[1] == [11.52, 48.12]


@pytest.mark.asyncio
async def test_osrm_geometry_fallback():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(503, json={"code": "Error"})
    )) as client:
        coords = [(11.5, 48.1), (11.6, 48.2)]
        output, source = await fetch_route_geometry_ex(coords, "https://osrm.test", client=client)
        assert output == [[11.5, 48.1], [11.6, 48.2]]
        assert source == "straight_line"
        assert await fetch_route_geometry(coords, "", client=client) == output


@pytest.mark.asyncio
async def test_geocode_cache_avoids_second_network_call(tmp_path):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={
            "features": [{"geometry": {"coordinates": [11.582, 48.135]}, "properties": {"country": "Germany"}}]
        })
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        path = tmp_path / "cache.json"
        args = ("Schäftlarnstraße 10", "81371", "München")
        first = await geocode_address(*args, client=client, cache_path=path)
        second = await geocode_address(*args, client=client, cache_path=path)
    assert first == second == (48.135, 11.582)
    assert len(calls) == 1
    assert json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_geocode_no_results_fails(tmp_path):
    from app.services.geocoding import GeocodingError
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"features": []})
    )) as client:
        with pytest.raises(GeocodingError):
            await geocode_address("Unknown 999", "99999", "Nowhere", client=client,
                                  cache_path=tmp_path / "bad.json")


def test_geocode_endpoint_preserves_existing_coordinates():
    with TestClient(app) as client:
        response = client.post("/api/v1/geocode-orders", json={
            "orders": [{"id": "A", "lat": 48.1, "lon": 11.5, "demand": 3}]
        })
        assert response.status_code == 200, response.text
        assert response.json()["orders"][0]["lat"] == 48.1


def test_geocode_endpoint_rejects_ambiguous_inputs():
    with TestClient(app) as client:
        response = client.post("/api/v1/geocode-orders", json={
            "orders": [{"id": "A", "address": "Some road", "demand": 3}]
        })
        assert response.status_code == 422


def test_hard_caps_and_headers():
    with TestClient(app) as client:
        base = client.get("/api/v1/demo-scenario").json()
        assert client.post("/api/v1/optimize", json={
            **base, "orders": base["orders"] * 5
        }).status_code == 422
        assert client.post("/api/v1/optimize", json={
            **base, "vehicles": [{"id": f"V{i}", "capacity": 100} for i in range(31)]
        }).status_code == 422
        response = client.get("/")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"


def test_evaluate_routes_recalculates_shift_and_capacity():
    with TestClient(app) as client:
        demo = client.get("/api/v1/demo-scenario").json()
        scenario = {**demo, "orders": demo["orders"][:2],
                    "vehicles": [{"id": "V1", "capacity": 15, "max_shift_seconds": 28800}]}
        response = client.post("/api/v1/evaluate-routes", json={
            "scenario": scenario, "routes": [{"vehicle_id": "V1",
                                              "stop_ids": [o["id"] for o in scenario["orders"]]}],
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["routes"][0]["geometry_source"] == "straight_line"
        assert len(body["routes"][0]["geometry"]) == 4
        assert body["routes"][0]["total_load"] == sum(o["demand"] for o in scenario["orders"])
        assert body["routes"][0]["total_duration_seconds"] >= body["routes"][0]["driving_seconds"]
        assert body["feasible"] is True


def test_evaluate_routes_rejects_missing_orders():
    with TestClient(app) as client:
        demo = client.get("/api/v1/demo-scenario").json()
        demo["orders"] = demo["orders"][:2]
        response = client.post("/api/v1/evaluate-routes", json={
            "scenario": demo, "routes": [{"vehicle_id": demo["vehicles"][0]["id"],
                                          "stop_ids": [demo["orders"][0]["id"]]}],
        })
        assert response.status_code == 422
