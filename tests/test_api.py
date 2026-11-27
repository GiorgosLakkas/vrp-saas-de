"""
End-to-end tests for `POST /api/v1/optimize` and `GET /health` through
FastAPI's TestClient, on a realistic 80-order Munich delivery dataset.

Nothing is taken on trust from the response: route distances are recomputed
from the returned stop order using the same offline matrices, loads from the
request's demands, and time-window lateness by simulating each route. A bug in
the id <-> index mapping, the vehicle assignment, or the savings arithmetic
would therefore be caught rather than pass silently.

The tests run offline: OSRM_BASE_URL is unset, so distances come from the
deterministic Haversine fallback (see tests/test_osrm.py for the OSRM client).
"""

from __future__ import annotations

import copy
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.routes import UNASSIGNED, get_matrix_provider, get_osrm_base_url
from app.main import app
from app.services.osrm import MatrixResult, fallback_matrices

URL = "/api/v1/optimize"

# Approximate district centroids (lat, lon) of Munich.
DISTRICTS = {
    "Altstadt": (48.1374, 11.5755), "Schwabing": (48.1600, 11.5860),
    "Maxvorstadt": (48.1500, 11.5680), "Haidhausen": (48.1330, 11.6030),
    "Sendling": (48.1160, 11.5450), "Obergiesing": (48.1090, 11.5890),
    "Neuhausen": (48.1550, 11.5380), "Laim": (48.1370, 11.5000),
    "Pasing": (48.1500, 11.4600), "Bogenhausen": (48.1500, 11.6300),
    "Moosach": (48.1830, 11.5000), "Milbertshofen": (48.1900, 11.5600),
    "Trudering": (48.1300, 11.6700), "Thalkirchen": (48.1000, 11.5400),
}
DEPOT = {"lat": 48.1228, "lon": 11.5497, "address": "Grosshalle Sendling, Muenchen (approx.)"}


def munich_request(n=80, seed=42, n_vehicles=10, capacity=150.0, **solver_config) -> dict:
    """Deterministic delivery dataset: orders cluster around real districts,
    demands are integers in [1, 20], service takes 2-10 minutes."""
    rng = np.random.default_rng(seed)
    names = list(DISTRICTS)
    orders = []
    for k in range(n):
        lat0, lon0 = DISTRICTS[names[rng.integers(len(names))]]
        orders.append({
            "id": f"ORD-{k + 1:03d}",
            "lat": round(float(lat0 + rng.normal(0, 0.006)), 6),
            "lon": round(float(lon0 + rng.normal(0, 0.009)), 6),
            "demand": float(rng.integers(1, 21)),
            "service_seconds": float(rng.integers(120, 601)),
        })
    return {
        "depot": dict(DEPOT),
        "vehicles": [{"id": f"VAN-{i + 1:02d}", "capacity": capacity} for i in range(n_vehicles)],
        "orders": orders,
        "solver_config": solver_config,
    }


# --------------------------------------------------------------------------
# Fixtures and independent verification helpers
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def client():
    # Entering the context runs the lifespan: solver warm-up happens here, as
    # it would at service start, not inside a measured request.
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    yield
    app.dependency_overrides.clear()


def simulate_route(req: dict, dur, nodes: list[int], enforce_breaks: bool, departure: float = 0.0) -> tuple[float, float, float]:
    """Independent event-by-event clock, intentionally not the solver's
    analytical work-clock / inverse mapping implementation."""
    orders = req["orders"]
    clock = work = violation = 0.0
    next_pause = 21600.0
    pause = 1800.0

    def advance(amount, opening=None):
        nonlocal clock, work, next_pause, pause
        while (clock < opening if opening is not None else amount > 0.0):
            if enforce_breaks and work >= next_pause:
                clock += pause
                next_pause += 10800.0 if pause == 1800.0 else 21600.0
                pause = 900.0
                continue
            remaining = opening - clock if opening is not None else amount
            step = min(remaining, next_pause - work) if enforce_breaks else remaining
            work += step
            clock += step
            if opening is None:
                amount -= step

    for a, b in zip(nodes[:-1], nodes[1:]):
        advance(float(dur[a, b]))
        if b == 0:
            break
        order = orders[b - 1]
        hi = order.get("latest_seconds")
        if hi is not None:
            violation += max(0.0, departure + clock - hi)
        advance(0.0, opening=float(order.get("earliest_seconds") or 0.0) - departure)
        advance(float(order["service_seconds"]))
    return work, clock, violation


def matrices_for(req: dict):
    coords = [(req["depot"]["lon"], req["depot"]["lat"])] + [(o["lon"], o["lat"]) for o in req["orders"]]
    return fallback_matrices(coords)  # (duration_s, distance_m)


def verify_solution(req: dict, body: dict, *, expect_all_served: bool = True) -> dict:
    """Recompute everything the response claims. Returns per-route facts."""
    dur, dist = matrices_for(req)
    index = {o["id"]: k for k, o in enumerate(req["orders"], start=1)}
    orders = {o["id"]: o for o in req["orders"]}
    vehicles = {v["id"]: v for v in req["vehicles"]}

    served: list[str] = []
    facts = []
    total_km = 0.0
    for route in body["routes"]:
        nodes = [0] + [index[s] for s in route["stop_ids"]] + [0]
        km = sum(dist[a, b] for a, b in zip(nodes[:-1], nodes[1:])) / 1000.0
        load = sum(orders[s]["demand"] for s in route["stop_ids"])
        enforce = req.get("solver_config", {}).get("enforce_arbzg_breaks", False)
        departure = route["depot_departure_seconds"]
        config = req.get("solver_config", {})
        assert config.get("earliest_departure_seconds", 0.0) - 1e-6 <= departure
        assert departure <= config.get("latest_departure_seconds", 0.0) + 1e-6
        _, shift, _ = simulate_route(req, dur, nodes, enforce, departure)
        returned = route["depot_return_seconds"]
        assert returned == pytest.approx(departure + shift, rel=1e-9, abs=1e-6)
        previous = departure
        for stop in route["stops_detail"]:
            assert previous <= stop["arrival_seconds"] + 1e-6
            assert stop["arrival_seconds"] <= stop["start_service_seconds"] + 1e-6
            assert stop["start_service_seconds"] <= stop["departure_seconds"] + 1e-6
            previous = stop["departure_seconds"]
        assert previous <= returned + 1e-6
        for event in route["break_events"]:
            assert departure <= event["start_seconds"] <= event["end_seconds"] <= returned + 1e-6
            assert event["end_seconds"] - event["start_seconds"] == pytest.approx(event["duration_seconds"])

        assert route["total_distance_km"] == pytest.approx(km, rel=1e-9, abs=1e-9)
        assert route["total_load"] == pytest.approx(load)
        # shift = driving + service + idle waiting (+ ArbZG break when enabled)
        assert route["total_duration_seconds"] == pytest.approx(shift, rel=1e-9)
        assert route["vehicle_id"] in vehicles or route["vehicle_id"] == UNASSIGNED
        assert len(route["stop_ids"]) > 0
        served += route["stop_ids"]
        total_km += km
        facts.append({"route": route, "load": load, "km": km, "nodes": nodes})

    if expect_all_served:
        assert sorted(served) == sorted(orders), "every order served exactly once"
    assert len(served) == len(set(served)), "no order served twice"

    assert body["optimized_distance_km"] == pytest.approx(total_km, rel=1e-9)
    init, opt = body["initial_distance_km"], body["optimized_distance_km"]
    assert body["savings_percent"] == pytest.approx(100.0 * (init - opt) / init, rel=1e-9, abs=1e-9)
    return {"facts": facts, "dur": dur, "dist": dist, "vehicles": vehicles, "index": index}


def total_time_window_violation(req: dict, ctx: dict) -> float:
    enforce = req.get("solver_config", {}).get("enforce_arbzg_breaks", False)
    return sum(simulate_route(req, ctx["dur"], f["nodes"], enforce, f["route"].get("depot_departure_seconds", 0.0))[2] for f in ctx["facts"])


# --------------------------------------------------------------------------
# Health
# --------------------------------------------------------------------------


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["solver_ready"] is True  # warm-up ran in the lifespan
    assert "version" in body


# --------------------------------------------------------------------------
# The headline end-to-end scenario
# --------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [42, 7, 123])
def test_munich_80_orders_end_to_end(client, seed):
    req = munich_request(n=80, seed=seed)
    assert len(req["orders"]) == 80
    assert all(1 <= o["demand"] <= 20 for o in req["orders"])

    t0 = time.perf_counter()
    r = client.post(URL, json=req)
    elapsed = time.perf_counter() - t0

    assert r.status_code == 200, r.text
    body = r.json()
    ctx = verify_solution(req, body)

    # positive savings over the constructed starting solution
    assert body["initial_distance_km"] > body["optimized_distance_km"] > 0.0
    assert body["savings_percent"] > 0.0

    # 100% capacity feasibility, checked against each route's OWN vehicle
    assert body["feasible"] is True
    for f in ctx["facts"]:
        cap = ctx["vehicles"][f["route"]["vehicle_id"]]["capacity"]
        assert f["load"] <= cap + 1e-9, f"{f['route']['vehicle_id']} overloaded: {f['load']} > {cap}"
    assert len({f["route"]["vehicle_id"] for f in ctx["facts"]}) == len(ctx["facts"])  # one route per vehicle

    # response time
    assert elapsed < 5.0, f"request took {elapsed:.2f} s"
    assert 0.0 < body["solve_time_ms"] < 5000.0

    # offline run is flagged as estimated
    assert any("estimates" in w for w in body["warnings"])


def test_time_limit_bounds_the_whole_request(client):
    req = munich_request(n=80, seed=42, time_limit_seconds=1.0, max_iterations=1_000_000)
    t0 = time.perf_counter()
    r = client.post(URL, json=req)
    elapsed = time.perf_counter() - t0
    assert r.status_code == 200
    body = r.json()
    verify_solution(req, body)
    assert body["feasible"] is True
    assert elapsed < 1.5, f"time_limit_seconds=1.0 but request took {elapsed:.2f} s"


def test_same_request_gives_the_same_plan_when_iteration_bound(client):
    req = munich_request(n=60, seed=5, max_iterations=100)  # ends long before any deadline
    a = client.post(URL, json=req).json()
    b = client.post(URL, json=req).json()
    assert [r["stop_ids"] for r in a["routes"]] == [r["stop_ids"] for r in b["routes"]]
    assert a["optimized_distance_km"] == b["optimized_distance_km"]


def test_a_param_one_is_accepted(client):
    req = munich_request(n=40, seed=3, a_param=1)
    r = client.post(URL, json=req)
    assert r.status_code == 200
    verify_solution(req, r.json())


# --------------------------------------------------------------------------
# Time windows
# --------------------------------------------------------------------------


def test_generous_time_windows_are_feasible_and_verified(client):
    req = munich_request(n=40, seed=11)
    for k, o in enumerate(req["orders"]):
        if k % 2 == 0:
            o["earliest_seconds"] = 0.0
            o["latest_seconds"] = 8 * 3600.0
    body = client.post(URL, json=req).json()
    ctx = verify_solution(req, body)
    assert body["feasible"] is True
    assert total_time_window_violation(req, ctx) == pytest.approx(0.0, abs=1e-6)


def test_tight_time_windows_response_matches_independent_simulation(client):
    req = munich_request(n=40, seed=12)
    for k, o in enumerate(req["orders"]):
        o["earliest_seconds"] = 0.0
        o["latest_seconds"] = 2 * 3600.0 if k % 4 == 0 else 6 * 3600.0
    body = client.post(URL, json=req).json()
    ctx = verify_solution(req, body)
    violation = total_time_window_violation(req, ctx)
    if body["feasible"]:
        assert violation == pytest.approx(0.0, abs=1e-6)
    else:
        assert violation > 0.0 and any("Time windows" in w for w in body["warnings"])


def test_impossible_time_window_is_reported_not_hidden(client):
    req = munich_request(n=20, seed=13)
    far = max(req["orders"], key=lambda o: abs(o["lat"] - DEPOT["lat"]) + abs(o["lon"] - DEPOT["lon"]))
    far["latest_seconds"] = 30.0  # nobody reaches a far stop within 30 s
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is False
    assert any("Time windows" in w for w in body["warnings"])


# --------------------------------------------------------------------------
# Fleet mapping
# --------------------------------------------------------------------------


def test_mixed_capacities_use_each_vehicles_real_capacity(client):
    """Mixed fleets are no longer clamped to the smallest van: every route is
    planned against its OWN vehicle's capacity, and nothing is UNASSIGNED while
    the demand fits the fleet."""
    req = munich_request(n=60, seed=21)
    req["vehicles"] = (
        [{"id": f"BIG-{i}", "capacity": 150.0} for i in range(4)]
        + [{"id": f"SMALL-{i}", "capacity": 100.0} for i in range(8)]
    )
    body = client.post(URL, json=req).json()
    ctx = verify_solution(req, body)
    assert body["feasible"] is True
    assert not any(r["vehicle_id"] == UNASSIGNED for r in body["routes"])
    assert not any("Mixed vehicle capacities" in w or "UNASSIGNED" in w for w in body["warnings"])

    for f in ctx["facts"]:  # each route fits ITS vehicle
        assert f["load"] <= ctx["vehicles"][f["route"]["vehicle_id"]]["capacity"] + 1e-9
    # The largest vehicles are used first: the assigned capacities are exactly the
    # top-k of the fleet, and heavier routes sit on larger vans.
    by_load = sorted(ctx["facts"], key=lambda f: -f["load"])
    caps = [ctx["vehicles"][f["route"]["vehicle_id"]]["capacity"] for f in by_load]
    fleet = sorted((v["capacity"] for v in req["vehicles"]), reverse=True)
    assert sorted(caps, reverse=True) == fleet[: len(caps)]
    assert caps == sorted(caps, reverse=True)


def test_too_few_vehicles_is_infeasible_with_unassigned_routes(client):
    req = munich_request(n=80, seed=42, n_vehicles=2)  # ~840 demand, 2 x 150 capacity
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is False
    assert sum(1 for r in body["routes"] if r["vehicle_id"] == UNASSIGNED) >= 1
    assert any("vehicle" in w and UNASSIGNED in w for w in body["warnings"])
    assigned = [r["vehicle_id"] for r in body["routes"] if r["vehicle_id"] != UNASSIGNED]
    assert len(assigned) == len(set(assigned)) == 2


def test_shift_limit_is_checked_and_reported(client):
    tight = munich_request(n=40, seed=31)
    for v in tight["vehicles"]:
        v["max_shift_seconds"] = 1800.0  # 30 min: far too short
    body = client.post(URL, json=tight).json()
    verify_solution(tight, body)
    assert body["feasible"] is False
    assert any("Shift limit" in w for w in body["warnings"])

    ok = munich_request(n=40, seed=31)
    for v in ok["vehicles"]:
        v["max_shift_seconds"] = 24 * 3600.0
    body = client.post(URL, json=ok).json()
    assert body["feasible"] is True
    assert not any("Shift limit" in w for w in body["warnings"])


def test_single_order_and_zero_demand(client):
    req = munich_request(n=1, seed=1)
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is True and len(body["routes"]) == 1
    assert body["savings_percent"] == pytest.approx(0.0)

    req = munich_request(n=10, seed=2)
    for o in req["orders"]:
        o["demand"] = 0.0
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is True


# --------------------------------------------------------------------------
# OSRM integration points
# --------------------------------------------------------------------------


def test_unreachable_osrm_falls_back_and_says_so(client):
    app.dependency_overrides[get_osrm_base_url] = lambda: "http://127.0.0.1:9"  # closed port
    req = munich_request(n=30, seed=4)
    t0 = time.perf_counter()
    r = client.post(URL, json=req)
    assert r.status_code == 200
    body = r.json()
    verify_solution(req, body)  # fallback matrices are what we recompute with
    assert body["feasible"] is True
    assert any("estimates" in w and "ConnectError" in w for w in body["warnings"])
    assert time.perf_counter() - t0 < 5.0


def test_matrices_come_from_the_injected_provider(client):
    """Scaling every distance by 10 must scale the starting solution's length by
    exactly 10 (Clarke-Wright is scale-invariant) and drop the 'estimates' warning."""
    req = munich_request(n=40, seed=9, max_iterations=50)
    baseline = client.post(URL, json=req).json()

    async def provider(coordinates, base_url):
        dur, dist = fallback_matrices(coordinates)
        return MatrixResult(dur, dist * 10.0, "osrm")

    app.dependency_overrides[get_matrix_provider] = lambda: provider
    scaled = client.post(URL, json=req).json()
    assert scaled["initial_distance_km"] == pytest.approx(10.0 * baseline["initial_distance_km"], rel=1e-9)
    assert not any("estimates" in w for w in scaled["warnings"])


def test_wrong_sized_matrices_from_provider_are_a_502(client):
    async def provider(coordinates, base_url):
        d = np.zeros((2, 2))
        return MatrixResult(d, d, "osrm")

    app.dependency_overrides[get_matrix_provider] = lambda: provider
    r = client.post(URL, json=munich_request(n=5, seed=1))
    assert r.status_code == 502


# --------------------------------------------------------------------------
# Validation (all must be rejected with 422 before any work is done)
# --------------------------------------------------------------------------


def _mutate(fn):
    req = munich_request(n=5, seed=1)
    fn(req)
    return req


INVALID = {
    "demand_exceeds_every_vehicle": lambda q: q["orders"][0].update(demand=999.0),
    "a_param_3": lambda q: q["solver_config"].update(a_param=3),
    "a_param_0": lambda q: q["solver_config"].update(a_param=0),
    "no_orders": lambda q: q.update(orders=[]),
    "no_vehicles": lambda q: q.update(vehicles=[]),
    "duplicate_order_ids": lambda q: q["orders"][1].update(id=q["orders"][0]["id"]),
    "duplicate_vehicle_ids": lambda q: q["vehicles"][1].update(id=q["vehicles"][0]["id"]),
    "lat_out_of_range": lambda q: q["orders"][0].update(lat=95.0),
    "lon_out_of_range": lambda q: q["depot"].update(lon=200.0),
    "negative_demand": lambda q: q["orders"][0].update(demand=-1.0),
    "negative_service": lambda q: q["orders"][0].update(service_seconds=-5.0),
    "window_reversed": lambda q: q["orders"][0].update(earliest_seconds=500.0, latest_seconds=100.0),
    "zero_capacity": lambda q: q["vehicles"][0].update(capacity=0.0),
    "zero_time_limit": lambda q: q["solver_config"].update(time_limit_seconds=0.0),
    "zero_iterations": lambda q: q["solver_config"].update(max_iterations=0),
    "missing_depot": lambda q: q.pop("depot"),
    "empty_order_id": lambda q: q["orders"][0].update(id=""),
}


@pytest.mark.parametrize("name", list(INVALID))
def test_invalid_requests_are_rejected_with_422(client, name):
    r = client.post(URL, json=_mutate(INVALID[name]))
    assert r.status_code == 422, f"{name}: {r.status_code} {r.text[:200]}"


def test_more_than_1000_orders_is_rejected(client):
    req = munich_request(n=5, seed=1)
    req["orders"] = [dict(req["orders"][0], id=f"X-{i}") for i in range(1001)]
    assert client.post(URL, json=req).status_code == 422


def test_defaults_match_the_documented_solver_config(client):
    from app.api.routes import SolverConfigIn

    cfg = SolverConfigIn()
    assert (cfg.max_iterations, cfg.time_limit_seconds, cfg.a_param) == (1500, 5.0, 2)
    req = munich_request(n=10, seed=1)
    req.pop("solver_config")  # omitted entirely -> defaults
    assert client.post(URL, json=req).status_code == 200


def test_request_does_not_mutate_between_calls(client):
    req = munich_request(n=15, seed=6)
    snapshot = copy.deepcopy(req)
    client.post(URL, json=req)
    assert req == snapshot

# ==========================================================================
# Sprint 9D: explicit heterogeneous fleet overflow
# ==========================================================================


def _overflow_request():
    req = munich_request(n=5, seed=4, n_vehicles=2, capacity=100.,
                         max_iterations=20)
    req["vehicles"] = [
        {"id": "BIG", "capacity": 200., "max_shift_seconds": 30000.},
        {"id": "SMALL", "capacity": 50., "max_shift_seconds": 12000.},
    ]
    for order, demand in zip(req["orders"], [120., 40., 40., 40., 40.]):
        order["demand"] = demand
    return req


def test_partial_overflow_fulfills_max_cardinality_example(client):
    req = _overflow_request()
    response = client.post(URL, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    verify_solution(req, body)
    assert body["feasible"] is False
    assert body["served_routes_feasible"] is True
    assert body["served_orders_count"] == 4
    assert body["unassigned_orders_count"] == 1
    assert body["unassigned_orders"][0]["id"] == req["orders"][0]["id"]
    assert body["unassigned_orders"][0]["reason"] == "insufficient_remaining_capacity"
    assert body["served_distance_km"] == pytest.approx(
        sum(r["total_distance_km"] for r in body["routes"] if r["dispatchable"]))
    assert body["savings_percent"] == 0.
    assigned = {r["vehicle_id"]: r for r in body["routes"] if r["dispatchable"]}
    assert set(assigned) <= {"BIG", "SMALL"}
    assert assigned  # Consolidating onto BIG is valid when it reduces distance.
    vehicle_caps = {v["id"]: v["capacity"] for v in req["vehicles"]}
    vehicle_shifts = {v["id"]: v["max_shift_seconds"] for v in req["vehicles"]}
    for vehicle_id, route in assigned.items():
        assert route["total_load"] <= vehicle_caps[vehicle_id] + 1e-9
        assert route["total_duration_seconds"] <= vehicle_shifts[vehicle_id] + 1e-6
    assert len([r for r in body["routes"] if not r["dispatchable"]]) == 1
    placeholder = next(r for r in body["routes"] if not r["dispatchable"])
    assert placeholder["vehicle_id"] == UNASSIGNED
    assert not placeholder["navigation_urls"]
    assert not placeholder["geometry"]


def test_partial_overflow_priority_preserves_important_large_order(client):
    req = _overflow_request()
    req["orders"][0]["priority"] = 10
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    fulfilled = {
        oid for r in body["routes"] if r["dispatchable"] for oid in r["stop_ids"]
    }
    assert req["orders"][0]["id"] in fulfilled
    assert all(info["id"] not in fulfilled for info in body["unassigned_orders"])


def test_manual_edits_preserve_unassigned_reporting(client):
    req = _overflow_request()
    optimized = client.post(URL, json=req)
    assert optimized.status_code == 200, optimized.text
    base = optimized.json()
    proposed = [
        {"vehicle_id": r["vehicle_id"], "stop_ids": r["stop_ids"]}
        for r in base["routes"]
    ]
    response = client.post("/api/v1/evaluate-routes", json={
        "scenario": req, "routes": proposed,
    })
    assert response.status_code == 200, response.text
    body = response.json()
    verify_solution(req, body)
    assert not body["feasible"]
    assert body["served_routes_feasible"]
    assert body["unassigned_orders_count"] == 1
    assert body["unassigned_orders"][0]["reason"] == "not_assigned_by_dispatcher"
    assert all(not r["navigation_urls"] for r in body["routes"]
               if not r["dispatchable"])


def test_overflow_rejects_reserved_vehicle_and_invalid_priority(client):
    req = _overflow_request()
    req["vehicles"][0]["id"] = UNASSIGNED
    assert client.post(URL, json=req).status_code == 422
    req = _overflow_request()
    req["orders"][0]["priority"] = 101
    assert client.post(URL, json=req).status_code == 422

def test_geocoding_preserves_priority_for_overflow(client):
    req = _overflow_request()
    order = req["orders"][0]
    response = client.post("/api/v1/geocode-orders", json={
        "orders": [{
            "id": order["id"], "lat": order["lat"], "lon": order["lon"],
            "demand": order["demand"], "priority": 87,
        }]
    })
    assert response.status_code == 200, response.text
    assert response.json()["orders"][0]["priority"] == 87


def test_manual_evaluation_preserves_patched_matrix_warning(client):
    note = "2 unreachable pair(s) patched from Haversine estimate"
    req = munich_request(n=2, n_vehicles=1, capacity=100., max_iterations=20)
    async def provider(coords, base_url):
        durations, distances = fallback_matrices(coords)
        return MatrixResult(durations, distances, "osrm", note)
    app.dependency_overrides[get_matrix_provider] = lambda: provider
    response = client.post("/api/v1/evaluate-routes", json={
        "scenario":req,
        "routes":[{"vehicle_id":req["vehicles"][0]["id"],
                   "stop_ids":[o["id"] for o in req["orders"]]}],
    })
    assert response.status_code == 200, response.text
    assert response.json()["matrix_source"] == "osrm"
    assert note in response.json()["warnings"]


@pytest.mark.parametrize("field,value",[
    ("capacity","Infinity"),("max_shift_seconds","Infinity"),
    ("demand","Infinity"),("service_seconds","Infinity"),
    ("earliest_seconds","Infinity"),("latest_seconds","Infinity"),
])
def test_nonfinite_request_values_rejected(client,field,value):
    req = munich_request(n=2,n_vehicles=1,capacity=100.)
    target = req["vehicles"][0] if field in ("capacity","max_shift_seconds") else req["orders"][0]
    target[field] = value
    assert client.post(URL,json=req).status_code == 422


def test_raw_nonfinite_json_returns_validation_error(client):
    import json
    req = munich_request(n=2,n_vehicles=1,capacity=100.)
    req["orders"][0]["service_seconds"] = float("inf")
    response = client.post(URL,content=json.dumps(req),headers={"Content-Type":"application/json"})
    assert response.status_code == 422


@pytest.mark.parametrize("value", [np.nan, np.inf, -1.0])
@pytest.mark.parametrize("matrix", ["distance","duration"])
def test_invalid_provider_matrices_rejected_for_both_compute_paths(client,value,matrix):
    async def provider(coords, base_url):
        duration, distance = fallback_matrices(coords)
        (distance if matrix=="distance" else duration)[0,1] = value
        return MatrixResult(duration,distance,"osrm")
    app.dependency_overrides[get_matrix_provider] = lambda: provider
    req = munich_request(n=2,n_vehicles=1,capacity=100.)
    assert client.post(URL,json=req).status_code == 502
    proposed = [{"vehicle_id":req["vehicles"][0]["id"],"stop_ids":[o["id"] for o in req["orders"]]}]
    assert client.post("/api/v1/evaluate-routes",json={"scenario":req,"routes":proposed}).status_code == 502
