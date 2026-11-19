"""
Commercial constraints: shift duration, waiting, the German ArbZG break rule,
fixed fleets with heterogeneous capacities, and duration/time-window-safe
Phase 2 repair.

Expected numbers are worked out by hand in the comments, so these tests do not
merely re-run the solver's own arithmetic. API-level checks go through
`test_api.verify_solution`, which re-simulates every route with an independent
model (waiting and ArbZG breaks included).
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.routes import UNASSIGNED
from app.main import app
from app.solver.engine import (
    EngineConfig,
    SolverEngine,
    auto_duration_penalty_weight,
)
from app.solver.local_search import Phase1Config, Phase1Oscillator
from app.solver.mip_repair import (
    MipRepairConfig,
    mip_repair,
    precompute_cost_benefit,
    restore_capacity_feasibility,
)
from app.solver.state import SolverState, arbzg_break_seconds
from test_api import URL, matrices_for, munich_request, verify_solution

INF = float("inf")


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    yield
    app.dependency_overrides.clear()


def uniform(n_nodes: int, value: float = 100.0) -> np.ndarray:
    m = np.full((n_nodes, n_nodes), value)
    np.fill_diagonal(m, 0.0)
    return m


# ==========================================================================
# 1. Shift duration = driving + service + idle waiting
# ==========================================================================


def waiting_state(**overrides) -> SolverState:
    """Route 0 -> 1 -> 2 -> 0.  Legs: 0->1 = 100 s, 1->2 = 50 s, 2->0 = 200 s.
    Service: customer 1 = 30 s, customer 2 = 20 s."""
    dur = np.array([[0, 100, 200], [100, 0, 50], [200, 50, 0]], dtype=float)
    kw = dict(
        earliest_arrival=np.array([0.0, 500.0, 100.0]),  # customer 1 opens at 500 s
        latest_arrival=np.array([INF, INF, INF]),
        routes=[[0, 1, 2, 0]],
    )
    kw.update(overrides)
    return SolverState(dur, dur, np.array([0.0, 1, 1]), np.array([0.0, 30, 20]), 10.0, 1e9, **kw)


def test_idle_waiting_is_part_of_the_shift():
    state = waiting_state()
    # t=0 leave; reach 1 at 100, open at 500 -> wait 400, serve 30 -> 530;
    # reach 2 at 580 (opened at 100: no wait), serve 20 -> 600; home at 800.
    assert state.route_work_seconds[0] == pytest.approx(800.0)
    assert state.route_durations[0] == pytest.approx(800.0)
    driving, service, waiting = 100 + 50 + 200, 30 + 20, 500 - 100
    assert state.route_work_seconds[0] == pytest.approx(driving + service + waiting)

    # The same route without windows has no waiting: 350 + 50.
    plain = waiting_state(earliest_arrival=None, latest_arrival=None)
    assert plain.route_durations[0] == pytest.approx(400.0)


def test_lateness_is_a_violation_not_waiting():
    state = waiting_state(
        earliest_arrival=np.array([0.0, 0.0, 0.0]),
        latest_arrival=np.array([INF, 50.0, INF]),  # reached at 100 > 50
    )
    assert state.route_work_seconds[0] == pytest.approx(400.0)  # nobody waits
    assert state.total_time_window_violation == pytest.approx(50.0)


def test_waiting_can_push_a_route_over_its_shift_limit():
    state = waiting_state()
    state.max_shift_duration = 700.0
    state.evaluate()
    assert state.total_duration_excess == pytest.approx(100.0)  # 800 - 700
    assert state.is_feasible() is False
    state.max_shift_duration = 800.0
    state.evaluate()
    assert state.total_duration_excess == 0.0 and state.is_feasible() is True


def test_duration_excess_is_part_of_the_objective():
    state = waiting_state(duration_penalty_weight=7.0)
    state.max_shift_duration = 700.0
    state.penalty_weight, state.tw_penalty_weight = 11.0, 13.0
    cost = state.evaluate()
    assert cost == pytest.approx(state.routing_distance_cost + 7.0 * 100.0)  # +700

    state.duration_penalty_weight = 0.0
    assert state.evaluate() == pytest.approx(state.routing_distance_cost)


def test_empty_vehicle_slot_has_no_duration_and_no_cost():
    d = uniform(3)
    state = SolverState(
        d, d, np.array([0.0, 1, 1]), np.array([0.0, 10, 10]), 5.0, 1e9,
        routes=[[0, 1, 2, 0]], route_capacities=[5.0, 5.0],
    )
    assert state.routes[1] == [0, 0]
    assert state.route_durations[1] == 0.0 and state.route_distances[1] == 0.0
    assert state.penalized_route_cost([0, 0], 1) == 0.0


# ==========================================================================
# 2. German Working Hours Act (ArbZG) break rule
# ==========================================================================


def one_customer_state(service: float, enforce: bool, max_shift: float = 1e9) -> SolverState:
    """Route 0 -> 1 -> 0 with 1000 s legs, so work = 2000 + service."""
    dur = np.array([[0, 1000], [1000, 0]], dtype=float)
    return SolverState(
        dur, dur, np.array([0.0, 1]), np.array([0.0, service]), 5.0, max_shift,
        routes=[[0, 1, 0]], enforce_arbzg_breaks=enforce,
    )


@pytest.mark.parametrize(
    "service, work, brk",
    [
        (19_600, 21_600, 0),  # exactly 6 h: no break (the rule is "more than")
        (19_601, 21_601, 1_800),  # just over 6 h: 30 min
        (30_400, 32_400, 1_800),  # exactly 9 h: still only 30 min
        (30_401, 32_401, 2_700),  # just over 9 h: 45 min in total
        (1_000, 3_000, 0),  # an ordinary short shift
    ],
)
def test_arbzg_break_thresholds(service, work, brk):
    on = one_customer_state(service, enforce=True)
    assert on.route_work_seconds[0] == pytest.approx(work)
    assert on.route_durations[0] == pytest.approx(work + brk)
    assert arbzg_break_seconds(work) == brk

    off = one_customer_state(service, enforce=False)  # default: rule not applied
    assert off.route_durations[0] == pytest.approx(work)


def test_arbzg_break_is_off_by_default():
    d = uniform(2)
    assert SolverState(d, d, np.array([0.0, 1]), np.zeros(2), 5.0, 1e9).enforce_arbzg_breaks is False


def test_waiting_counts_towards_the_six_hour_threshold():
    # 2000 s driving + 1000 s service is only 50 min of "active" work, but the
    # vehicle idles 19,000 s for a window that opens at 20,000 s: 22,000 s of
    # work in total, so the 30 min break applies.
    dur = np.array([[0, 1000], [1000, 0]], dtype=float)
    state = SolverState(
        dur, dur, np.array([0.0, 1]), np.array([0.0, 1000.0]), 5.0, 1e9,
        earliest_arrival=np.array([0.0, 20_000.0]), latest_arrival=np.array([INF, INF]),
        routes=[[0, 1, 0]], enforce_arbzg_breaks=True,
    )
    assert state.route_work_seconds[0] == pytest.approx(22_000.0)
    assert state.route_durations[0] == pytest.approx(22_000.0 + 1_800.0)


def test_the_break_itself_can_break_the_shift_limit():
    # 21,601 s of work fits a 22,000 s limit, but the mandatory 30 min does not.
    assert one_customer_state(19_601, enforce=False, max_shift=22_000).is_feasible() is True
    on = one_customer_state(19_601, enforce=True, max_shift=22_000)
    assert on.total_duration_excess == pytest.approx(23_401 - 22_000)
    assert on.is_feasible() is False


# ==========================================================================
# 3. Active shift optimization (the search repairs a violation)
# ==========================================================================


def shift_violation_state(duration_penalty_weight: float) -> SolverState:
    """Seven customers, every leg 100 s, service 1000 s each. Route 0 serves six
    of them: 7 legs + 6 x 1000 = 6,700 s against a 5,000 s limit (1,700 s over);
    route 1 serves one (1,200 s). Moving two customers over gives 4,500 s and
    3,400 s, and costs no extra distance (9 legs either way)."""
    d = uniform(8)
    service = np.array([0.0] + [1000.0] * 7)
    return SolverState(
        d, d, np.ones(8) * np.array([0] + [1] * 7), service, 10.0, 5_000.0,
        routes=[[0, 1, 2, 3, 4, 5, 6, 0], [0, 7, 0]],
        duration_penalty_weight=duration_penalty_weight,
    )


def test_local_search_resolves_a_route_that_violates_max_shift():
    state = shift_violation_state(50.0)
    assert state.total_duration_excess == pytest.approx(1_700.0)
    assert state.is_feasible() is False

    osc = Phase1Oscillator(state, Phase1Config(seed=0))
    assert osc.best_state is None  # nothing feasible to start with
    best = osc.run(40)

    assert best.is_feasible() and best.total_duration_excess == 0.0
    assert max(best.route_durations) <= 5_000.0
    assert sorted(c for r in best.routes for c in r[1:-1]) == list(range(1, 8))


def test_without_the_penalty_the_search_would_only_report_it():
    """The behaviour this task replaces: with the duration weight at zero nothing
    pushes work off the long route, so the violation survives."""
    osc = Phase1Oscillator(shift_violation_state(0.0), Phase1Config(seed=0))
    osc.run(40)
    assert osc.best_state is None  # never became shift-feasible


def test_the_arbzg_break_makes_the_search_split_a_route():
    """3 customers x 7,100 s service, 100 s legs: 21,700 s of work crosses 6 h, so
    the 30 min break makes the shift 23,500 s against a 23,000 s limit. With two
    vehicles the search must open the empty one; without the rule one route is fine."""
    d = uniform(4)
    service = np.array([0.0, 7_100.0, 7_100.0, 7_100.0])
    kw = dict(routes=[[0, 1, 2, 3, 0]], route_capacities=[10.0, 10.0])

    off = SolverState(d, d, np.array([0, 1.0, 1, 1]), service, 10.0, 23_000.0, **kw)
    assert off.is_feasible() and len(off.active_routes()) == 1

    on = SolverState(d, d, np.array([0, 1.0, 1, 1]), service, 10.0, 23_000.0,
                     enforce_arbzg_breaks=True, **kw)
    assert on.total_duration_excess == pytest.approx(500.0)
    best = Phase1Oscillator(on, Phase1Config(seed=0)).run(30)
    assert best.is_feasible()
    assert len(best.active_routes()) == 2
    assert all(s <= 23_000.0 for s in best.route_durations)


def metric_instance(n: int, seed: int):
    rng = np.random.default_rng(seed)
    size = n + 1
    pts = rng.uniform(0, 20_000, (size, 2))
    pts[0] = (10_000, 10_000)
    base = np.sqrt(((pts[:, None] - pts[None, :]) ** 2).sum(-1))
    dist = base * rng.uniform(1.0, 1.4, (size, size))
    np.fill_diagonal(dist, 0.0)
    dem = np.zeros(size)
    dem[1:] = rng.integers(1, 6, n)
    svc = np.zeros(size)
    svc[1:] = rng.uniform(300, 900, n)
    return dist, dist / 10.0, dem, svc


def test_construction_respects_the_shift_limit():
    dist, dur, dem, svc = metric_instance(30, 1)
    free = SolverState(dist, dur, dem, svc, 1e6, 1e9).build_initial_solution("savings")
    limited = SolverState(dist, dur, dem, svc, 1e6, 12_000.0).build_initial_solution("savings")
    assert len(free.routes) == 1  # unlimited: everything merges into one route
    assert len(limited.routes) > 1
    assert limited.total_duration_excess == 0.0 and limited.is_feasible()


def test_auto_duration_penalty_scales_with_the_instance():
    dist, dur, _, _ = metric_instance(20, 2)
    w = auto_duration_penalty_weight(dist, dur)
    assert w == pytest.approx(5.0 * dist.max() / dur.max())  # 5 x characteristic speed (m/s)
    assert auto_duration_penalty_weight(dist * 10, dur) == pytest.approx(10 * w)  # tracks the distance unit
    assert auto_duration_penalty_weight(np.zeros((2, 2)), np.zeros((2, 2))) == 50.0
    eng = SolverEngine(dist, dur, np.ones(21), np.zeros(21), 100.0, 1e9,
                       config=EngineConfig(time_budget_seconds=0.5, max_iterations=5))
    eng.solve()
    assert eng.stats.duration_penalty_weight == pytest.approx(w)


# ---- API level ---------------------------------------------------------------


def test_api_shift_limit_binds_and_is_respected(client):
    base = munich_request(n=40, seed=11, capacity=1_000.0, n_vehicles=10, max_iterations=200)
    free = client.post(URL, json=base).json()
    verify_solution(base, free)

    limited = munich_request(n=40, seed=11, capacity=1_000.0, n_vehicles=10, max_iterations=200)
    for v in limited["vehicles"]:
        v["max_shift_seconds"] = 4 * 3600.0
    body = client.post(URL, json=limited).json()
    ctx = verify_solution(limited, body)

    assert body["feasible"] is True
    assert len(body["routes"]) > len(free["routes"])  # the limit really splits the work
    dur = ctx["dur"]
    for f in ctx["facts"]:
        _, shift, _ = __import__("test_api").simulate_route(limited, dur, f["nodes"], False)
        assert shift <= 4 * 3600.0 + 1e-6


def _order_service_for_work(req: dict, work_target: float) -> None:
    """Set one order's service so that route work = work_target exactly."""
    dur, _ = matrices_for(req)
    req["orders"][0]["service_seconds"] = work_target - dur[0, 1] - dur[1, 0]


@pytest.mark.parametrize(
    "work, brk",
    [(20_000, 0), (21_599, 0), (21_601, 1_800), (23_000, 1_800), (32_401, 2_700), (34_000, 2_700)],
)
def test_api_reports_the_arbzg_break_in_the_route_duration(client, work, brk):
    req = munich_request(n=1, seed=3, n_vehicles=1, capacity=100.0, max_iterations=20)
    _order_service_for_work(req, float(work))

    off = client.post(URL, json=req).json()
    assert off["routes"][0]["total_duration_seconds"] == pytest.approx(work)

    req["solver_config"]["enforce_arbzg_breaks"] = True
    on = client.post(URL, json=req).json()
    assert on["routes"][0]["total_duration_seconds"] == pytest.approx(work + brk)
    verify_solution(req, on)  # independent simulation agrees


def test_api_reports_waiting_in_the_route_duration(client):
    req = munich_request(n=1, seed=3, n_vehicles=1, capacity=100.0, max_iterations=20)
    req["orders"][0].update(earliest_seconds=10_000.0, service_seconds=300.0)
    body = client.post(URL, json=req).json()
    dur, _ = matrices_for(req)
    expected = 10_000.0 + 300.0 + dur[1, 0]  # leaves at 0, waits for 10,000, serves, returns
    assert body["routes"][0]["total_duration_seconds"] == pytest.approx(expected)
    assert expected > dur[0, 1] + 300.0 + dur[1, 0] + 5_000  # waiting dominates
    verify_solution(req, body)


def test_api_break_that_overruns_the_shift_changes_the_plan(client):
    """Three orders whose best single route has exactly 24,000 s of work. Limit
    25,000 s: one route fits - until the mandatory 30 min is added (25,800 s)."""
    req = munich_request(n=3, seed=5, n_vehicles=3, capacity=1_000.0, max_iterations=100)
    dur, dist = matrices_for(req)
    best = min(
        itertools.permutations([1, 2, 3]),
        key=lambda p: sum(dist[a, b] for a, b in zip((0,) + p, p + (0,))),
    )
    driving = sum(dur[a, b] for a, b in zip((0,) + best, best + (0,)))
    for o in req["orders"]:
        o["service_seconds"] = (24_000.0 - driving) / 3.0
    for v in req["vehicles"]:
        v["max_shift_seconds"] = 25_000.0

    off = client.post(URL, json=req).json()
    verify_solution(req, off)
    assert off["feasible"] is True and len(off["routes"]) == 1

    req["solver_config"]["enforce_arbzg_breaks"] = True
    on = client.post(URL, json=req).json()
    verify_solution(req, on)
    assert on["feasible"] is True
    assert len(on["routes"]) >= 2
    assert all(r["total_duration_seconds"] <= 25_000.0 + 1e-6 for r in on["routes"])


# ==========================================================================
# 4. Fixed fleet and heterogeneous capacities: state level
# ==========================================================================


def test_fixed_fleet_has_one_slot_per_vehicle_with_its_own_capacity():
    d = uniform(7)
    dem = np.array([0, 60.0, 60, 60, 20, 20, 20])
    state = SolverState(
        d, d, dem, np.zeros(7), 100.0, 1e9,
        route_capacities=[100.0, 200.0, 100.0, 200.0],  # deliberately unsorted
        routes=[[0, 1, 2, 3, 0], [0, 4, 5, 6, 0]],
    )
    assert list(state.route_capacities) == [200.0, 200.0, 100.0, 100.0]  # sorted descending
    assert state.max_vehicles == 4 and len(state.routes) == 4  # padded with empty slots
    assert state.routes[2] == [0, 0] and state.routes[3] == [0, 0]
    assert list(state.true_capacities()) == [200.0, 200.0, 100.0, 100.0]
    # 180 on a 200 van is fine; the 60 route sits well inside it too
    assert state.true_capacity_excess() == 0.0 and state.is_feasible()

    # the SAME 180 units on a 100-unit van is a 80-unit overload
    state.routes = [[0, 4, 5, 6, 0], [0, 0], [0, 1, 2, 3, 0], [0, 0]]
    state.evaluate()
    assert state.true_capacity_excess() == pytest.approx(80.0)
    assert state.is_feasible() is False


def test_canonicalize_puts_the_heavy_route_on_the_big_van():
    d = uniform(5)
    dem = np.array([0, 90.0, 90, 10, 10])
    state = SolverState(
        d, d, dem, np.zeros(5), 100.0, 1e9, route_capacities=[200.0, 100.0],
        routes=[[0, 3, 4, 0], [0, 1, 2, 0]],  # light route on the 200 van, 180 on the 100 van
    )
    assert state.true_capacity_excess() == pytest.approx(80.0)
    state.canonicalize_routes()
    state.evaluate()
    assert state.routes[0] == [0, 1, 2, 0] and state.true_capacity_excess() == 0.0


def test_fixed_fleet_validation_and_copy():
    d = uniform(4)
    args = (d, d, np.array([0, 1.0, 1, 1]), np.zeros(4), 5.0, 1e9)
    with pytest.raises(ValueError):
        SolverState(*args, route_capacities=[5.0], routes=[[0, 1, 0], [0, 2, 0]])  # more routes than vans
    with pytest.raises(ValueError):
        SolverState(*args, route_capacities=[5.0, 5.0], max_vehicles=3)
    with pytest.raises(ValueError):
        SolverState(*args, route_capacities=[5.0, -1.0])

    homog = SolverState(*args, max_vehicles=3, routes=[[0, 1, 2, 3, 0]])
    assert list(homog.route_capacities) == [5.0, 5.0, 5.0] and len(homog.routes) == 3

    s = SolverState(*args, route_capacities=[5.0, 3.0], routes=[[0, 1, 0], [0, 2, 3, 0]],
                    enforce_arbzg_breaks=True, duration_penalty_weight=9.0)
    c = s.copy()
    assert list(c.route_capacities) == [5.0, 3.0] and c.fixed_fleet
    assert c.enforce_arbzg_breaks and c.duration_penalty_weight == 9.0
    assert c.total_cost == pytest.approx(s.total_cost)


@pytest.mark.parametrize("seed", [2, 3, 4])
def test_fleet_size_caps_the_routes_even_when_plain_savings_would_open_more(seed):
    """93% fill: unconstrained Clarke-Wright wants 5 routes but only 4 vans exist.
    The fixed-fleet solver must fit the orders into 4."""
    n, V, cap = 14, 4, 100.0
    rng = np.random.default_rng(seed)
    pts = rng.uniform(0, 20_000, (n + 1, 2))
    pts[0] = (10_000, 10_000)
    base = np.sqrt(((pts[:, None] - pts[None, :]) ** 2).sum(-1))
    dist = base * rng.uniform(1.0, 1.4, (n + 1, n + 1))
    np.fill_diagonal(dist, 0.0)
    raw = rng.uniform(0.5, 1.5, n)
    dem = np.zeros(n + 1)
    dem[1:] = np.maximum(1.0, np.round(raw / raw.sum() * 0.93 * V * cap))
    assert dem.sum() <= V * cap

    flexible = SolverState(dist, dist / 10, dem, np.zeros(n + 1), cap, 1e9).build_initial_solution("savings")
    assert len(flexible.routes) > V, "precondition: the unconstrained plan exceeds the fleet"

    engine = SolverEngine(
        dist, dist / 10, dem, np.zeros(n + 1), cap, 1e9, route_capacities=[cap] * V,
        config=EngineConfig(time_budget_seconds=3.0, max_iterations=300, phase1=Phase1Config(seed=0)),
    )
    best = engine.solve()
    assert len(best.routes) == V  # exactly V slots, never more
    assert len(best.active_routes()) <= V
    assert engine.stats.feasible and best.true_capacity_excess() == 0.0
    assert sorted(c for r in best.routes for c in r[1:-1]) == list(range(1, n + 1))


# ==========================================================================
# 5. Heterogeneous fleet through the API
# ==========================================================================


def _partition(rng, total, parts, lo, hi):
    while True:
        x = rng.integers(lo, hi + 1, size=parts - 1)
        last = total - int(x.sum())
        if lo <= last <= hi:
            return np.append(x, last)


def hetero_request(seed: int) -> dict:
    """40 orders, 520 units, two 100-unit vans and two 200-unit vans (600 total)."""
    req = munich_request(n=40, seed=seed, max_iterations=300)
    rng = np.random.default_rng(1000 + seed)
    for o, d in zip(req["orders"], _partition(rng, 520, 40, 5, 21)):
        o["demand"] = float(d)
    req["vehicles"] = [
        {"id": "S1", "capacity": 100.0}, {"id": "S2", "capacity": 100.0},
        {"id": "L1", "capacity": 200.0}, {"id": "L2", "capacity": 200.0},
    ]
    return req


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
def test_mixed_fleet_routes_every_order_feasibly_across_the_four_vans(client, seed):
    req = hetero_request(seed)
    assert sum(o["demand"] for o in req["orders"]) == 520.0
    body = client.post(URL, json=req).json()
    ctx = verify_solution(req, body)  # every order exactly once, distances/durations recomputed

    assert body["feasible"] is True
    assert not any(r["vehicle_id"] == UNASSIGNED for r in body["routes"])  # zero UNASSIGNED stops
    assert len(body["routes"]) <= 4
    assert sum(len(r["stop_ids"]) for r in body["routes"]) == 40
    assert sum(r["total_load"] for r in body["routes"]) == pytest.approx(520.0)

    for f in ctx["facts"]:  # each route fits ITS OWN van
        assert f["load"] <= ctx["vehicles"][f["route"]["vehicle_id"]]["capacity"] + 1e-9
    # 520 > 4 x 100: planning for the smallest van is impossible, so the 200s are
    # genuinely used (>100 on a route) and at least three vans are needed.
    assert max(f["load"] for f in ctx["facts"]) > 100.0
    assert len(body["routes"]) >= 3
    assert not any("exceeds total fleet capacity" in w for w in body["warnings"])
    assert body["savings_percent"] >= 0.0
    # canonicalize_routes() should put the heaviest routes on the biggest vans:
    # heavier loads must not sit on a van smaller than a lighter route's van.
    # (Catches a no-op canonicalize_routes() regression that the plain per-route
    # capacity check above cannot: feasibility alone can hold by luck of the
    # construction order even when the heavy/light van assignment is scrambled.)
    by_load = sorted(ctx["facts"], key=lambda f: -f["load"])
    caps_by_load = [ctx["vehicles"][f["route"]["vehicle_id"]]["capacity"] for f in by_load]
    assert caps_by_load == sorted(caps_by_load, reverse=True)


def test_demand_beyond_the_fleet_marks_routes_unassigned_and_says_why(client):
    req = hetero_request(0)
    req["vehicles"] = [
        {"id": "S1", "capacity": 100.0}, {"id": "S2", "capacity": 100.0},
        {"id": "L1", "capacity": 200.0},  # 400 < 520
    ]
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is False
    assert any(r["vehicle_id"] == UNASSIGNED for r in body["routes"])
    assert any("exceeds total fleet capacity" in w for w in body["warnings"])


def test_more_vehicles_than_orders_is_fine(client):
    req = munich_request(n=3, seed=2, n_vehicles=10, capacity=150.0, max_iterations=50)
    req["vehicles"][0]["capacity"] = 40.0
    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is True and len(body["routes"]) <= 3


@pytest.mark.parametrize("seed", [1, 14, 18])
def test_api_never_opens_more_routes_than_vehicles_when_demand_fits(client, seed):
    n, V, cap = 36, 4, 100.0
    req = munich_request(n=n, seed=seed, n_vehicles=V, capacity=cap, max_iterations=300)
    rng = np.random.default_rng(2000 + seed)
    for o, d in zip(req["orders"], _partition(rng, 372, n, 3, 20)):
        o["demand"] = float(d)

    dur, dist = matrices_for(req)
    dem = np.array([0.0] + [o["demand"] for o in req["orders"]])
    flexible = SolverState(dist, dur, dem, np.zeros(n + 1), cap, 1e9).build_initial_solution("savings")
    assert len(flexible.routes) > V, "precondition: unconstrained savings would exceed the fleet"

    body = client.post(URL, json=req).json()
    verify_solution(req, body)
    assert body["feasible"] is True and len(body["routes"]) <= V
    assert not any(r["vehicle_id"] == UNASSIGNED for r in body["routes"])


# ==========================================================================
# 6. Phase 2 repair is heterogeneous-capacity aware
# ==========================================================================


def test_repair_uses_each_slots_real_capacity():
    """Slot 0 is a 200-unit van holding 150; slot 1 is a 100-unit van holding 130.
    The 30-unit overload must go to slot 0 (50 spare). A scalar capacity would
    either see no problem (200) or overload slot 0 as well (100).

    NOTE: an earlier version of this test used five 26-unit customers in slot 1
    (sum 130). That is a test-arithmetic bug, not a solver bug: with only 26-unit
    chunks to move, no combination zeroes both slots at once (move 1 -> excess 4
    on slot 1; move 2 -> 52 units land on slot 0's 50 spare -> excess 2 there
    instead). The MIP's excess_after == 2.0 was in fact the true minimum over all
    subsets, which pytest.approx(0.0) correctly caught as wrong. Fixed by giving
    slot 1 one 30-unit customer sized to exactly fill slot 0's spare capacity."""
    d = uniform(9)
    dem = np.array([0, 50.0, 50, 50, 30, 25, 25, 25, 25])
    state = SolverState(
        d, d, dem, np.zeros(9), 200.0, 1e9, route_capacities=[200.0, 100.0],
        routes=[[0, 1, 2, 3, 0], [0, 4, 5, 6, 7, 8, 0]],
    )
    assert list(state.route_loads) == [150.0, 130.0]
    assert state.true_capacity_excess() == pytest.approx(30.0)

    res = mip_repair(state, MipRepairConfig(a_param=2, time_limit_seconds=2.0, warm_start=False))
    assert res.capacity_feasible and res.applied
    assert state.true_capacity_excess() == 0.0
    assert state.route_loads[0] <= 200.0 and state.route_loads[1] <= 100.0
    assert sum(state.route_loads) == 280.0
    assert all(mv.to_route == 0 for mv in res.moves)  # only slot 0 has room


def test_repair_can_open_an_empty_vehicle():
    """Slot 0 holds 130 on a 100 van, slot 1 is full, slot 2 is empty. The only
    place the overload can go is the idle vehicle."""
    d = uniform(9)
    dem = np.array([0, 26.0, 26, 26, 26, 26, 45, 45, 0])
    state = SolverState(
        d, d, dem[:8], np.zeros(8), 100.0, 1e9, route_capacities=[100.0, 100.0, 100.0],
        routes=[[0, 1, 2, 3, 4, 5, 0], [0, 6, 7, 0]],
    )
    assert state.routes[2] == [0, 0]
    assert list(state.route_loads) == [130.0, 90.0, 0.0]

    res = mip_repair(state, MipRepairConfig(a_param=2, time_limit_seconds=2.0, warm_start=False))
    assert res.capacity_feasible
    assert any(mv.to_route == 2 for mv in res.moves)
    assert len(state.routes) == 3 and len(state.active_routes()) == 3  # the idle van is now used
    assert state.true_capacity_excess() == 0.0


# ==========================================================================
# 7. Phase 2 repair never breaks the shift limit or time windows
# ==========================================================================


def guard_state(*, with_third_route: bool) -> SolverState:
    """A: customers 1-4 (4 units on a 3-unit van, 900 s shift). B: customer 5 with
    a 1,000 s service (1,200 s shift, limit 1,300). C: customer 6 (300 s shift).
    Legs are 100 s everywhere. Moving a customer into B would add 200 s and break
    the limit (1,400 s); into C it is fine. Distances make B the CHEAP target
    (10 vs 100), so only the safety logic can steer the repair to C."""
    n = 6 if with_third_route else 5
    size = n + 1
    dist = uniform(size)
    for i in range(1, 5):
        dist[i, 5] = dist[5, i] = 10.0  # customers 1-4 sit right next to customer 5
    dur = uniform(size)
    service = np.zeros(size)
    service[1:5] = 100.0
    service[5] = 1000.0
    if with_third_route:
        service[6] = 100.0
    caps = [3.0, 3.0, 3.0] if with_third_route else [3.0, 3.0]
    routes = [[0, 1, 2, 3, 4, 0], [0, 5, 0]] + ([[0, 6, 0]] if with_third_route else [])
    return SolverState(
        dist, dur, np.array([0.0] + [1.0] * n), service, 3.0, 1_300.0,
        route_capacities=caps, routes=routes,
    )


def test_unsafe_insertions_are_filtered_out_of_the_cost_benefit_table():
    state = guard_state(with_third_route=True)
    assert [round(x) for x in state.route_durations] == [900, 1200, 300]
    cb = precompute_cost_benefit(state)
    assert cb.guarded
    for i in (1, 2, 3, 4):
        assert cb.insertion_cost[i, 1] == INF  # into B: 1,200 + 200 > 1,300
        assert np.isfinite(cb.insertion_cost[i, 2])  # into C: fine
        assert cb.insertion_time[i, 2] == pytest.approx(200.0)  # +1 leg +100 s service
    assert cb.route_shift.tolist() == pytest.approx([900.0, 1200.0, 300.0])


def test_repair_steers_the_overload_to_the_route_with_shift_slack():
    """Only the capacity-fixing move is constrained to avoid B; the MIP's
    objective also rewards any other distance-profitable, fully-safe reshuffle
    it can find (documented in HANDOFF.md), so asserting the exact move list
    (e.g. == [2]) is over-strict -- an earlier version of this test did that and
    failed on a run that additionally relocated two already-feasible customers
    for a cheaper total distance. `canonicalize_routes()` also re-sorts routes
    by load after repair, so B is not guaranteed to stay at index 1 either.
    What actually matters -- and is what this guards -- is that B's *contents*
    and shift are never touched, and the whole solution stays feasible."""
    state = guard_state(with_third_route=True)
    res = mip_repair(state, MipRepairConfig(a_param=2, time_limit_seconds=2.0))
    assert res.applied and res.capacity_feasible
    b_route = next(r for r in state.routes if 5 in r)
    assert b_route == [0, 5, 0]  # B untouched, wherever canonicalize put it
    assert state.total_duration_excess == 0.0 and state.is_feasible()


def test_repair_refuses_to_trade_a_capacity_overload_for_a_shift_violation():
    """Only B has room and every move into it breaks its shift limit: the honest
    outcome is no repair and a reported residual, never a silent new violation."""
    state = guard_state(with_third_route=False)
    before = [r[:] for r in state.routes]
    res = mip_repair(state, MipRepairConfig(a_param=2, time_limit_seconds=2.0))
    assert not res.applied and not res.capacity_feasible
    assert res.excess_after == pytest.approx(1.0)
    assert state.routes == before
    assert state.total_duration_excess == 0.0


def test_duration_guard_stops_two_individually_safe_moves_adding_up():
    """A has 5 units on a 3-unit van, B has 1 and slack for ONE more customer
    (300 s slack, +200 s each): each insertion is individually safe, two are not.
    The linearised guard must keep the second one out."""
    n = 6
    dist = uniform(n + 1)
    dur = uniform(n + 1)
    service = np.array([0.0, 100, 100, 100, 100, 100, 700])
    state = SolverState(
        dist, dur, np.array([0.0] + [1.0] * 6), service, 3.0, 1_200.0,
        route_capacities=[3.0, 3.0], routes=[[0, 1, 2, 3, 4, 5, 0], [0, 6, 0]],
    )
    assert [round(x) for x in state.route_durations] == [1100, 900]
    assert state.true_capacity_excess() == pytest.approx(2.0)

    res = mip_repair(state, MipRepairConfig(a_param=2, time_limit_seconds=2.0, warm_start=False))
    assert res.applied and res.rollback_reason is None  # the MIP itself kept it safe
    assert len(res.moves) == 1  # one customer moves, not two
    assert res.excess_after == pytest.approx(1.0)  # honest partial repair
    assert state.total_duration_excess == 0.0
    assert state.route_durations[1] == pytest.approx(1100.0)


def test_repair_puts_a_customer_after_a_tight_window_not_before_it():
    """B's customer 5 must be reached by t=150 (currently at 100). Inserting any
    customer in front of it makes it late; behind it is fine. The in-front slot is
    far cheaper in distance, so only the safety filter picks the right slot.

    DIAGNOSIS (was marked unclear in HANDOFF.md): the original assertion
    `state.routes[1][1] == 5` fails because the MIP additionally relocates
    customer 5 itself to the front of the OTHER route. dist[0, 5] and dist[5, i]
    were never overridden (only dist[0, i] and dist[i, 5] for i in 1..4 were),
    so customer 5's own arrival time is identical no matter which route it is
    attached to, and relocating it there is a safe, purely distance-profitable
    reshuffle (same mechanism the previous test's extra moves use) -- not a
    constraint violation. Printing state.routes and
    state.total_time_window_violation after repair confirms zero violation in
    every observed run: the safety filter (independently verified by
    `test_unsafe_insertions_are_filtered_out_of_the_cost_benefit_table`) is
    applied symmetrically to every candidate, including customer 5's own
    relocation. `canonicalize_routes()` also re-sorts by load afterwards, so
    neither the route index nor "the route object that used to be B" is stable
    to assert on. What IS invariant -- the real safety property worth
    guarding -- is that customer 5 ends up first in whichever route holds it
    (the only position the precomputed filter allows a shared route to have),
    and that no time-window violation is ever introduced."""
    n = 5
    dist = uniform(n + 1)
    for i in range(1, 5):
        dist[0, i] = dist[i, 5] = 10.0  # in front of 5 is very cheap
    dur = uniform(n + 1)
    latest = np.full(n + 1, INF)
    latest[5] = 150.0
    state = SolverState(
        dist, dur, np.array([0.0] + [1.0] * 5), np.full(n + 1, 100.0) * np.array([0] + [1] * 5),
        3.0, 1e9, earliest_arrival=np.zeros(n + 1), latest_arrival=latest,
        route_capacities=[3.0, 3.0], routes=[[0, 1, 2, 3, 4, 0], [0, 5, 0]],
    )
    assert state.total_time_window_violation == 0.0
    cb = precompute_cost_benefit(state)
    assert all(cb.insertion_pos[i, 1] == 1 for i in (1, 2, 3, 4))  # after customer 5, never before

    res = mip_repair(state, MipRepairConfig(a_param=2, time_limit_seconds=2.0))
    assert res.applied and res.capacity_feasible
    assert state.total_time_window_violation == 0.0
    assert state.true_capacity_excess() == 0.0
    b_route = next(r for r in state.routes if 5 in r)
    assert b_route.index(5) == 1  # 5 is always first in whatever route holds it
    assert len(b_route) - 2 <= 3  # route capacity (3.0) is respected regardless of shape


def test_restore_feasibility_reports_a_safe_residual_instead_of_breaking_the_shift():
    state = guard_state(with_third_route=False)
    res = restore_capacity_feasibility(state, MipRepairConfig(time_limit_seconds=1.0))
    assert not res.capacity_feasible
    assert state.total_duration_excess == 0.0
    assert state.true_capacity_excess() == pytest.approx(1.0)

# ==========================================================================
# Sprint 9: vehicle-specific shift limits
# ==========================================================================


def test_vehicle_shift_limits_stay_paired_and_survive_copy():
    d = uniform(3)
    state = SolverState(
        d, d, np.array([0., 2., 4.]), np.array([0., 400., 0.]),
        10., 1e9, route_capacities=[5., 10.], route_shift_limits=[1000., 300.],
        routes=[[0, 2, 0], [0, 1, 0]],
    )
    assert list(state.true_capacities()) == [10., 5.]
    assert list(state.shift_limits()) == [300., 1000.]
    assert state.is_feasible()
    state.routes = [[0, 1, 0], [0, 2, 0]]
    state.evaluate()
    assert state.total_duration_excess == pytest.approx(300.)
    assert not state.is_feasible()
    copied = state.copy()
    assert copied.total_duration_excess == pytest.approx(300.)
    assert list(copied.shift_limits()) == [300., 1000.]
    assert copied.route_shift_limits is not state.route_shift_limits


def test_construction_matches_routes_to_both_capacity_and_shift():
    d = uniform(3)
    state = SolverState(
        d, d, np.array([0., 5., 9.]), np.array([0., 500., 0.]),
        10., 1e9, route_capacities=[10., 5.], route_shift_limits=[300., 1000.],
    ).build_initial_solution()
    assert state.routes == [[0, 2, 0], [0, 1, 0]]
    assert state.is_feasible()
    state.canonicalize_routes()
    assert state.routes == [[0, 2, 0], [0, 1, 0]]


def test_mixed_shift_mip_filters_short_vehicle_insertions():
    d = uniform(3)
    state = SolverState(
        d, d, np.array([0., 1., 1.]), np.array([0., 400., 0.]),
        10., 1e9, route_capacities=[10., 10.], route_shift_limits=[1000., 300.],
        routes=[[0, 1, 0], [0, 2, 0]],
    )
    cb = precompute_cost_benefit(state)
    assert cb.guarded
    assert np.isinf(cb.insertion_cost[1, 1])
    assert np.isfinite(cb.insertion_cost[2, 0])


@pytest.mark.parametrize("limits", [[100.], [100., 0.], [100., float("nan")]])
def test_invalid_per_vehicle_shift_limits(limits):
    d = uniform(3)
    with pytest.raises(ValueError, match="route_shift_limits"):
        SolverState(d, d, np.array([0., 1., 1.]), np.zeros(3), 10., 1e9,
                    route_capacities=[10., 10.], route_shift_limits=limits)


@pytest.mark.parametrize("long_shift", [10000., None])
def test_api_uses_longer_shift_even_on_a_smaller_vehicle(client, long_shift):
    req = munich_request(n=1, seed=3, n_vehicles=2, capacity=100., max_iterations=20)
    short, long = req["vehicles"]
    short.update(capacity=100., max_shift_seconds=1000.)
    long.update(capacity=20., max_shift_seconds=long_shift)
    req["orders"][0]["demand"] = 1.
    _order_service_for_work(req, 5000.)
    response = client.post(URL, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    verify_solution(req, body)
    assert body["feasible"] is True
    assert len(body["routes"]) == 1
    assert body["routes"][0]["vehicle_id"] == long["id"]
    assert body["routes"][0]["total_duration_seconds"] == pytest.approx(5000.)

# ==========================================================================
# Sprint 9B: break-aware timeline
# ==========================================================================


def test_break_delays_downstream_arrival_and_breaks_time_window():
    from app.solver.state import route_schedule_details, planned_break_intervals
    d = uniform(3, 100.)
    svc = np.array([0., 21500., 100.])
    earliest = np.zeros(3)
    latest = np.array([INF, INF, 22000.])
    route = [0, 1, 2, 0]
    work, shift, late, details = route_schedule_details(
        route, d, svc, earliest, latest, True)
    # Stop 1 leaves at exactly 6h; the next positive leg requires the break.
    assert details[0, 3] == pytest.approx(21600.)
    assert details[1, 0] == pytest.approx(23500.)
    assert late == pytest.approx(1500.)
    assert work == pytest.approx(21900.)
    assert shift == pytest.approx(23700.)
    assert planned_break_intervals(shift - work) == ([(21600., 23400.)], False)
    state = SolverState(d, d, np.array([0., 1., 1.]), svc, 10., 1e9,
                        earliest_arrival=earliest, latest_arrival=latest,
                        routes=[route], enforce_arbzg_breaks=True)
    assert state.total_time_window_violation == pytest.approx(late)
    assert not state.is_feasible()
    assert state.copy().total_time_window_violation == pytest.approx(late)


@pytest.mark.parametrize("opening,expected_start,expected_wait", [
    (22000., 23400., 1000.),
    (23400., 23400., 1000.),
    (24000., 24000., 1600.),
])
def test_break_overlap_waiting(opening, expected_start, expected_wait):
    from app.solver.state import route_schedule_details
    d = uniform(2, 20600.)
    work, shift, late, details = route_schedule_details(
        [0, 1, 0], d, np.array([0., 100.]),
        np.array([0., opening]), np.full(2, INF), True)
    assert details[0, 0] == 20600.
    assert details[0, 1] == pytest.approx(expected_start)
    assert details[0, 2] == pytest.approx(expected_wait)
    assert details[0, 3] == pytest.approx(expected_start + 100.)
    # Second pause falls during the long return leg.
    assert work == pytest.approx(41200. + 100. + expected_wait)
    assert shift == pytest.approx(work + 2700.)
    assert late == 0.


def test_exact_threshold_before_service_and_long_shift():
    from app.solver.state import route_schedule_details, planned_break_intervals
    d = np.array([[0., 21600.], [100., 0.]])
    work, shift, late, details = route_schedule_details(
        [0, 1, 0], d, np.array([0., 33000.]),
        np.zeros(2), np.full(2, INF), True)
    assert details[0, 0] == 21600.
    assert details[0, 1] == 23400.
    assert work == 54700.
    assert shift == 58300.
    intervals, truncated = planned_break_intervals(shift - work)
    assert intervals == [(21600., 23400.), (34200., 35100.), (56700., 57600.)]
    assert not truncated


def test_mip_filters_insertion_that_causes_break_delayed_customer():
    d = uniform(3, 100.)
    # Customer 1 is tight. Inserting 2 before 1 is distance-cheapest but
    # would push arrival beyond the 6h threshold; inserting after 1 is safe.
    dist = d.copy()
    dist[0, 2] = 10.
    dist[2, 1] = 10.
    d[0, 2] = 21600.
    d[2, 1] = 100.
    state = SolverState(
        dist, d, np.array([0., 1., 1.]), np.zeros(3), 10., 1e9,
        earliest_arrival=np.zeros(3), latest_arrival=np.array([INF, 22000., INF]),
        routes=[[0, 1, 0], [0, 2, 0]], enforce_arbzg_breaks=True)
    cb = precompute_cost_benefit(state)
    assert cb.insertion_pos[2, 0] == 1  # after tight customer, not before


def test_api_manual_and_optimized_break_timelines_agree(client):
    req = munich_request(n=1, seed=3, n_vehicles=1, capacity=100., max_iterations=20)
    _order_service_for_work(req, 34000.)
    req["solver_config"]["enforce_arbzg_breaks"] = True
    response = client.post(URL, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    verify_solution(req, body)
    route = body["routes"][0]
    assert route["break_seconds"] == pytest.approx(2700.)
    assert [event["duration_seconds"] for event in route["break_events"]] == [1800., 900.]
    assert sum(route[k] for k in ("driving_seconds", "service_seconds",
                                   "waiting_seconds", "break_seconds")) == pytest.approx(
        route["total_duration_seconds"])
    edited = client.post("/api/v1/evaluate-routes", json={
        "scenario": req,
        "routes": [{"vehicle_id": route["vehicle_id"], "stop_ids": route["stop_ids"]}],
    })
    assert edited.status_code == 200, edited.text
    manual = edited.json()["routes"][0]
    for key in ("break_events", "stops_detail", "total_duration_seconds", "break_seconds"):
        assert manual[key] == route[key]


def test_manual_route_reports_lateness_created_by_break(client):
    req = munich_request(n=2, seed=3, n_vehicles=1, capacity=100., max_iterations=20)
    dur, _ = matrices_for(req)
    req["orders"][0]["service_seconds"] = 21610. - dur[0, 1]
    req["orders"][1]["latest_seconds"] = 21610. + dur[1, 2] + 60.
    req["solver_config"]["enforce_arbzg_breaks"] = True
    response = client.post("/api/v1/evaluate-routes", json={
        "scenario": req,
        "routes": [{"vehicle_id": req["vehicles"][0]["id"],
                    "stop_ids": [o["id"] for o in req["orders"]]}],
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert not body["feasible"]
    assert body["routes"][0]["stops_detail"][1]["late_seconds"] == pytest.approx(1740.)


# ==========================================================================
# Sprint 9C: bounded departure-time search
# ==========================================================================


def test_departure_search_eliminates_waiting_without_changing_customer_windows():
    d = uniform(3, 100.)
    kw = dict(earliest_arrival=np.array([0., 3600., 0.]),
              latest_arrival=np.array([INF, 4000., 4100.]),
              routes=[[0, 1, 2, 0]])
    args = (d, d, np.array([0., 1., 1.]), np.array([0., 100., 100.]), 10., 600.)
    fixed = SolverState(*args, **kw)
    assert not fixed.is_feasible()
    flexible = SolverState(*args, departure_min=0., departure_max=4000., **kw)
    assert flexible.is_feasible()
    assert flexible.route_departures == pytest.approx([3500.])
    assert flexible.route_durations == pytest.approx([500.])
    assert flexible.total_time_window_violation == 0.
    clone = flexible.copy()
    assert clone.route_departures == flexible.route_departures
    assert clone.departure_max == 4000.


def test_departure_is_not_delayed_past_the_arrival_deadline():
    d = uniform(2, 100.)
    state = SolverState(d, d, np.array([0., 1.]), np.zeros(2), 10., 600.,
                        earliest_arrival=np.array([0., 0.]),
                        latest_arrival=np.array([INF, 150.]),
                        routes=[[0, 1, 0]], departure_min=0., departure_max=3600.)
    assert state.is_feasible()
    assert state.route_departures == [0.]


def test_positive_fixed_departure_keeps_elapsed_shift_and_offsets_breaks():
    d = uniform(2, 100.)
    state = SolverState(d, d, np.array([0., 1.]), np.array([0., 22000.]),
                        10., 1e9, routes=[[0, 1, 0]],
                        enforce_arbzg_breaks=True,
                        departure_min=3600., departure_max=3600.)
    assert state.route_departures == [3600.]
    assert state.route_work_seconds == pytest.approx([22200.])
    assert state.route_durations == pytest.approx([24000.])


def test_mip_insertion_reschedules_departure_before_rejecting_shift():
    d = uniform(3, 100.)
    args = (d, d, np.array([0., 1., 1.]), np.zeros(3), 10., 350.)
    kw = dict(earliest_arrival=np.array([0., 3600., 3600.]),
              latest_arrival=np.array([INF, 4000., 4000.]),
              routes=[[0, 1, 0], [0, 2, 0]])
    fixed = SolverState(*args, **kw)
    flexible = SolverState(*args, departure_max=4000., **kw)
    assert not fixed.is_feasible()
    assert flexible.is_feasible()
    cb = precompute_cost_benefit(flexible)
    assert np.isfinite(cb.insertion_cost[2, 0])
    assert cb.insertion_time[2, 0] == pytest.approx(100.)


@pytest.mark.parametrize("bounds", [(-1., 0.), (3600., 0.), (0., 90000.)])
def test_api_rejects_invalid_departure_windows(client, bounds):
    req = munich_request(n=1, seed=3, n_vehicles=1, capacity=100.)
    req["solver_config"].update(earliest_departure_seconds=bounds[0],
                                latest_departure_seconds=bounds[1])
    response = client.post(URL, json=req)
    assert response.status_code == 422


def test_api_departure_optimization_and_manual_evaluation_agree(client):
    req = munich_request(n=1, seed=3, n_vehicles=1, capacity=100., max_iterations=20)
    dur, _ = matrices_for(req)
    order = req["orders"][0]
    order["earliest_seconds"] = 3600. + float(dur[0, 1])
    order["latest_seconds"] = order["earliest_seconds"] + 60.
    expected = float(dur[0, 1] + dur[1, 0]) + order["service_seconds"]
    req["vehicles"][0]["max_shift_seconds"] = expected + 60.
    fixed = client.post(URL, json=req)
    assert fixed.status_code == 200
    assert not fixed.json()["feasible"]
    req["solver_config"].update(earliest_departure_seconds=0.,
                                latest_departure_seconds=3600.)
    response = client.post(URL, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["feasible"]
    verify_solution(req, body)
    route = body["routes"][0]
    assert route["depot_departure_seconds"] == pytest.approx(3600.)
    assert route["depot_return_seconds"] == pytest.approx(3600. + expected)
    assert route["waiting_seconds"] == pytest.approx(0., abs=1e-6)
    assert route["stops_detail"][0]["arrival_seconds"] == pytest.approx(order["earliest_seconds"])
    edited = client.post("/api/v1/evaluate-routes", json={
        "scenario": req,
        "routes": [{"vehicle_id": route["vehicle_id"], "stop_ids": route["stop_ids"]}],
    })
    assert edited.status_code == 200, edited.text
    manual = edited.json()["routes"][0]
    for key in ("depot_departure_seconds", "depot_return_seconds", "break_events",
                "stops_detail", "total_duration_seconds"):
        assert manual[key] == route[key]


def test_api_break_events_use_shared_planning_epoch(client):
    req = munich_request(n=1, seed=3, n_vehicles=1, capacity=100., max_iterations=20)
    _order_service_for_work(req, 34000.)
    req["solver_config"].update(enforce_arbzg_breaks=True,
                                earliest_departure_seconds=1800.,
                                latest_departure_seconds=1800.)
    response = client.post(URL, json=req)
    assert response.status_code == 200, response.text
    body = response.json()
    verify_solution(req, body)
    route = body["routes"][0]
    assert route["depot_departure_seconds"] == 1800.
    assert route["total_duration_seconds"] == pytest.approx(36700.)
    assert route["depot_return_seconds"] == pytest.approx(38500.)
    assert [event["start_seconds"] for event in route["break_events"]] == [23400., 36000.]
