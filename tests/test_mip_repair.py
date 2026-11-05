"""
Tests for app/solver/mip_repair.py (Phase 2) and app/solver/engine.py.

Fixture: a 60-node asymmetric instance whose routes are *intentionally
overloaded by 15%*: 10 routes of 6 customers, capacity 100; six routes carry
load 115 (+15%), four carry load 50. Total demand (890) is below total
capacity (1000), so a repair exists. Customers sit in angular sectors around
a central depot, giving the realistic cost structure Phase 2 would receive.

The latent coordinates are used ONLY to synthesize the test matrices; the
solver under test never sees them (CLAUDE.md rule 2).

What is verified, and why it is split this way:
- The MIP *formulation itself* restores feasibility (warm start disabled,
  solved cold to proven optimality) -- so a green result is not just the
  greedy heuristic talking.
- The default anytime configuration (warm start + 50 ms limit) restores
  feasibility with wall-clock < 100 ms.
- Exact cost-benefit pre-computation (S_i, C_{i,r}, pos_{i,r}) vs brute force.
- Model structure, deterministic state update, micro-surgery limits,
  honest failure reporting, and Phase 1 <-> Phase 2 engine integration.
"""

from __future__ import annotations

import time

import numpy as np
import pytest

from app.solver.engine import EngineConfig, SolverEngine
from app.solver.local_search import (
    Phase1Config,
    Phase1Oscillator,
    local_search_step,
    new_promises_matrix,
)
from app.solver.mip_repair import (
    MipRepairConfig,
    _build_model,
    mip_repair,
    precompute_cost_benefit,
    restore_capacity_feasibility,
    warmup,
)
from app.solver.state import SolverState

N = 60
CAP = 100.0
N_ROUTES = 10


@pytest.fixture(scope="module", autouse=True)
def _warm_jit_and_highs():
    """Pay numba compilation / HiGHS initialisation once, up front, so the
    latency test measures steady-state cost (as a warmed-up service would)."""
    warmup()


# --------------------------------------------------------------------------
# Synthetic data
# --------------------------------------------------------------------------


def _partition(rng, total: int, parts: int, lo: int, hi: int) -> np.ndarray:
    """`parts` integers in [lo, hi] summing exactly to `total`."""
    while True:
        x = rng.integers(lo, hi + 1, size=parts - 1)
        last = total - int(x.sum())
        if lo <= last <= hi:
            return np.append(x, last)


def make_overloaded_state(seed: int = 0, n_over: int = 6, cap: float = CAP) -> SolverState:
    rng = np.random.default_rng(seed)
    size = N + 1
    pts = rng.uniform(0, 20_000, (size, 2))
    pts[0] = (10_000, 10_000)
    base = np.sqrt(((pts[:, None] - pts[None, :]) ** 2).sum(-1))
    dist = base * rng.uniform(1.0, 1.4, (size, size))  # one-way / turn-penalty asymmetry
    dur = dist / rng.uniform(8.0, 14.0, (size, size))
    np.fill_diagonal(dist, 0.0)
    np.fill_diagonal(dur, 0.0)

    order = np.argsort(np.arctan2(pts[1:, 1] - pts[0, 1], pts[1:, 0] - pts[0, 0])) + 1
    per = N // N_ROUTES
    over = set(rng.permutation(N_ROUTES)[:n_over].tolist())

    demands = np.zeros(size)
    routes = []
    for r in range(N_ROUTES):
        ids = order[r * per : (r + 1) * per]
        if r in over:  # +15% overload
            demands[ids] = _partition(rng, int(round(1.15 * cap)), per, 15, 24)
        else:  # plenty of slack
            demands[ids] = _partition(rng, int(round(0.5 * cap)), per, 5, 12)
        routes.append([0] + ids.tolist() + [0])

    service = np.zeros(size)
    service[1:] = rng.uniform(60, 300, N)
    return SolverState(
        dist, dur, demands, service, cap, 1.0e9, routes=routes, penalty_weight=50.0
    )


def make_metric_data(n: int, seed: int):
    """Feasible-start instance for engine tests (matrices only)."""
    rng = np.random.default_rng(seed)
    size = n + 1
    pts = rng.uniform(0, 20_000, (size, 2))
    pts[0] = (10_000, 10_000)
    base = np.sqrt(((pts[:, None] - pts[None, :]) ** 2).sum(-1))
    dist = base * rng.uniform(1.0, 1.4, (size, size))
    dur = dist / rng.uniform(8, 14, (size, size))
    np.fill_diagonal(dist, 0.0)
    np.fill_diagonal(dur, 0.0)
    demands = np.zeros(size)
    demands[1:] = rng.integers(3, 13, n)
    service = np.zeros(size)
    service[1:] = rng.uniform(60, 300, n)
    return dist, dur, demands, service


def _assert_valid_partition(state: SolverState, n: int = N) -> None:
    seen: list[int] = []
    for route in state.routes:
        assert route[0] == 0 and route[-1] == 0
        seen.extend(route[1:-1])
    assert sorted(seen) == list(range(1, n + 1)), "every customer exactly once"


def _per_route_excess(state: SolverState) -> list[float]:
    """e_r recomputed from scratch, independent of any cached field."""
    return [max(0.0, state.route_load(r) - state.vehicle_capacity) for r in state.routes]


# --------------------------------------------------------------------------
# Fixture preconditions
# --------------------------------------------------------------------------


def test_fixture_is_overloaded_by_15_percent_and_repairable():
    state = make_overloaded_state()
    assert state.n == N
    assert not np.allclose(state.distance_matrix, state.distance_matrix.T)  # asymmetric
    loads = sorted(round(load) for load in state.route_loads)
    assert loads == [50] * 4 + [115] * 6  # six routes at exactly +15%
    assert state.true_capacity_excess() == pytest.approx(90.0)
    assert state.is_feasible() is False
    assert sum(state.route_loads) < CAP * len(state.routes)  # a repair can exist


# --------------------------------------------------------------------------
# Step 1: pre-computed cost-benefit analysis (exact vs brute force)
# --------------------------------------------------------------------------


def test_cost_benefit_matches_bruteforce():
    state = make_overloaded_state(seed=3)
    cb = precompute_cost_benefit(state)
    routes = state.routes

    for r_own, route in enumerate(routes):
        for k in range(1, len(route) - 1):
            i = route[k]
            assert cb.route_of[i] == r_own

            # S_i: bridge predecessor -> successor over i.
            without = route[:k] + route[k + 1 :]
            expected_s = state.route_distance(route) - state.route_distance(without)
            assert cb.savings[i] == pytest.approx(expected_s)

            for r, target in enumerate(routes):
                if r == r_own:
                    assert np.isinf(cb.insertion_cost[i, r])
                    assert cb.insertion_pos[i, r] == -1
                    continue
                base = state.route_distance(target)
                costs = [
                    state.route_distance(target[: p + 1] + [i] + target[p + 1 :]) - base
                    for p in range(len(target) - 1)
                ]
                assert cb.insertion_cost[i, r] == pytest.approx(min(costs))
                assert cb.insertion_pos[i, r] == int(np.argmin(costs))


# --------------------------------------------------------------------------
# Step 2: MIP model structure
# --------------------------------------------------------------------------


def _column(lp, j: int) -> dict[int, float]:
    a = lp.a_matrix_
    start, index, value = np.asarray(a.start_), np.asarray(a.index_), np.asarray(a.value_)
    return {int(index[p]): float(value[p]) for p in range(start[j], start[j + 1])}


def test_model_matches_the_specified_formulation():
    state = make_overloaded_state()
    cb = precompute_cost_benefit(state)
    a = 2
    model = _build_model(state, cb, a, 10_000.0)
    lp = model.lp
    m, R = N, N_ROUTES

    # Variables: x_i (N) + y_{i,r} for r != r(i) (N*(R-1)) + e_r (R).
    assert model.num_x == m
    assert model.num_y == m * (R - 1)
    assert lp.num_col_ == m + m * (R - 1) + R
    assert lp.num_row_ == m + 3 * R  # consistency + capacity + removal + insertion limits

    integrality = [int(t) for t in lp.integrality_]
    assert len(set(integrality[: m + model.num_y])) == 1  # all binaries share one type
    assert integrality[m + model.num_y] != integrality[0]  # e_r continuous
    assert np.all(np.asarray(lp.col_upper_)[: m + model.num_y] == 1.0)  # binary bounds
    assert np.all(np.asarray(lp.col_lower_) == 0.0)  # e_r >= 0 too

    # A customer is never re-inserted into the route it left.
    for k, i in enumerate(model.cust):
        assert model.ycol[k, cb.route_of[i]] == -1
        assert np.all(np.delete(model.ycol[k], cb.route_of[i]) >= 0)

    # Objective: x -> -S_i, y -> C_{i,r}, e -> 10000 * max_cost_scale.
    cost = np.asarray(lp.col_cost_)
    assert np.allclose(cost[:m], -cb.savings[model.cust])
    k, r = 5, (cb.route_of[model.cust[5]] + 1) % R
    assert cost[model.ycol[k, r]] == pytest.approx(cb.insertion_cost[model.cust[k], r])
    e_cost = cost[-R:]
    assert np.allclose(e_cost, e_cost[0])
    max_scale = e_cost[0] / 10_000.0
    assert max_scale >= np.abs(cb.savings[model.cust]).max() - 1e-6

    # Row bounds: consistency == 0; capacity <= Capacity - Load_r; limits <= a.
    lo, up = np.asarray(lp.row_lower_), np.asarray(lp.row_upper_)
    assert np.all(lo[:m] == 0.0) and np.all(up[:m] == 0.0)
    loads = np.array([state.route_load(rt) for rt in state.routes])
    assert np.allclose(up[m : m + R], CAP - loads)
    assert np.all(up[m + R : m + 3 * R] == a)

    # Coefficients of one x column and one y column.
    d_i = state.demands[model.cust[k]]
    r_own = cb.route_of[model.cust[k]]
    assert _column(lp, k) == {
        k: -1.0,  # consistency: -x_i
        m + r_own: -d_i,  # capacity of its own route: -d_i x_i
        m + R + r_own: 1.0,  # removal limit
    }
    assert _column(lp, int(model.ycol[k, r])) == {
        k: 1.0,  # consistency: +y_{i,r}
        m + r: d_i,  # capacity of target route: +d_i y_{i,r}
        m + 2 * R + r: 1.0,  # insertion limit
    }
    assert _column(lp, m + model.num_y + 3) == {m + 3: -1.0}  # -e_r in capacity row


# --------------------------------------------------------------------------
# The MIP formulation alone restores feasibility (no heuristic help)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_mip_formulation_alone_restores_feasibility_cold(seed):
    """Warm start OFF and a generous limit: HiGHS must find e_r == 0 for every
    route by itself and prove optimality."""
    state = make_overloaded_state(seed=seed)
    cfg = MipRepairConfig(a_param=2, warm_start=False, time_limit_seconds=10.0)
    res = mip_repair(state, cfg)

    assert res.status == "optimal"
    assert res.warm_started is False
    assert res.applied and res.capacity_feasible
    assert res.excess_before == pytest.approx(90.0)
    assert res.excess_after == 0.0
    assert _per_route_excess(state) == [0.0] * len(state.routes)  # e_r == 0 for all r
    assert state.is_feasible()
    _assert_valid_partition(state)


# --------------------------------------------------------------------------
# Headline requirement: 100% feasibility restored in < 100 ms
# --------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4])
def test_restores_feasibility_in_under_100ms(seed):
    state = make_overloaded_state(seed=seed)
    assert state.true_capacity_excess() == pytest.approx(90.0)

    t0 = time.perf_counter()
    res = mip_repair(state)  # default (anytime) configuration
    elapsed = time.perf_counter() - t0

    assert res.capacity_feasible, f"residual excess {res.excess_after}"
    assert _per_route_excess(state) == [0.0] * len(state.routes)  # e_r == 0 for every route
    assert state.true_capacity_excess() == 0.0
    assert state.is_feasible()
    assert elapsed < 0.100, f"took {elapsed * 1000:.1f} ms (status={res.status})"
    _assert_valid_partition(state)


# --------------------------------------------------------------------------
# Step 4: deterministic state update, exact recomputation
# --------------------------------------------------------------------------


def test_state_update_is_exact_and_consistent():
    state = make_overloaded_state(seed=1)
    res = mip_repair(state)
    assert res.applied and res.moves

    # Cached trackers equal a from-scratch recomputation.
    assert state.route_loads == pytest.approx([state.route_load(r) for r in state.routes])
    assert state.route_distances == pytest.approx([state.route_distance(r) for r in state.routes])
    fresh = SolverState(
        state.distance_matrix,
        state.duration_matrix,
        state.demands,
        state.service_times,
        state.vehicle_capacity,
        state.max_shift_duration,
        penalty_weight=state.penalty_weight,
        tw_penalty_weight=state.tw_penalty_weight,
        routes=state.routes,
    )
    assert state.total_cost == pytest.approx(fresh.total_cost)
    assert state.routing_distance_cost == pytest.approx(sum(state.route_distances))

    # Exactly the reported customers changed routes.
    original = make_overloaded_state(seed=1)
    old_route_of = {c: r for r, rt in enumerate(original.routes) for c in rt[1:-1]}
    moved = {mv.customer for mv in res.moves}
    for mv in res.moves:
        assert mv.from_route == old_route_of[mv.customer]
        assert mv.to_route != mv.from_route  # never re-inserted into r(i)
    new_loads = {tuple(sorted(rt[1:-1])): load for rt, load in zip(state.routes, state.route_loads)}
    assert all(load <= CAP + 1e-9 for load in new_loads.values())
    assert moved  # something genuinely moved


@pytest.mark.parametrize("a_param", [1, 2])
def test_micro_surgery_limits_and_core_structure_preserved(a_param):
    original = make_overloaded_state(seed=2)
    state = make_overloaded_state(seed=2)
    res = mip_repair(
        state, MipRepairConfig(a_param=a_param, warm_start=False, time_limit_seconds=5.0)
    )
    assert res.moves

    removed_per_route: dict[int, int] = {}
    inserted_per_route: dict[int, int] = {}
    for mv in res.moves:
        removed_per_route[mv.from_route] = removed_per_route.get(mv.from_route, 0) + 1
        inserted_per_route[mv.to_route] = inserted_per_route.get(mv.to_route, 0) + 1
    assert max(removed_per_route.values()) <= a_param
    assert max(inserted_per_route.values()) <= a_param

    # Customers that did not move keep their route AND their relative order.
    moved = {mv.customer for mv in res.moves}
    new_pos = {(ri, c): k for ri, rt in enumerate(state.routes) for k, c in enumerate(rt)}
    new_route_of = {c: ri for ri, rt in enumerate(state.routes) for c in rt[1:-1]}
    for old in original.routes:
        stayed = [c for c in old[1:-1] if c not in moved]
        if not stayed:
            continue
        new_ri = new_route_of[stayed[0]]
        assert all(new_route_of[c] == new_ri for c in stayed)
        positions = [new_pos[(new_ri, c)] for c in stayed]
        assert positions == sorted(positions)


def test_cold_exact_solve_is_deterministic():
    cfg = MipRepairConfig(a_param=2, warm_start=False, time_limit_seconds=10.0)
    a, b = make_overloaded_state(seed=4), make_overloaded_state(seed=4)
    mip_repair(a, cfg)
    mip_repair(b, cfg)
    assert a.routes == b.routes


def test_a_param_is_strictly_one_or_two():
    for bad in (0, 3, -1):
        with pytest.raises(ValueError):
            MipRepairConfig(a_param=bad)
    assert MipRepairConfig(a_param=1).a_param == 1
    assert MipRepairConfig(a_param=2).a_param == 2


# --------------------------------------------------------------------------
# Honest behaviour at the edges
# --------------------------------------------------------------------------


def test_already_feasible_state_is_left_untouched():
    state = make_overloaded_state()
    state.vehicle_capacity = 200.0
    state.evaluate()
    before = [r[:] for r in state.routes]
    res = mip_repair(state)
    assert res.status == "already_feasible"
    assert res.capacity_feasible and not res.applied and not res.moves
    assert state.routes == before


def test_unrepairable_instance_reports_residual_excess_honestly():
    """Every route at +15%: total demand 1150 > total capacity 1000. Moving
    customers between existing routes cannot help enough; the result must say
    so rather than claim success, and the state must stay a valid solution."""
    state = make_overloaded_state(n_over=10)
    assert sum(state.route_loads) > CAP * len(state.routes)
    res = mip_repair(state)
    assert res.capacity_feasible is False
    assert res.excess_after > 0.0
    assert res.excess_after <= res.excess_before + 1e-9
    assert state.true_capacity_excess() == pytest.approx(res.excess_after)
    _assert_valid_partition(state)


def test_gamma_relaxation_is_ignored_and_cleared():
    """Phase 1's relaxed capacity must never mask a real overload."""
    state = make_overloaded_state()
    state.capacity_relaxation_gamma = 1.25
    state.evaluate()
    assert state.total_capacity_excess == 0.0  # looks fine under relaxation...
    assert state.true_capacity_excess() > 0.0  # ...but is truly overloaded
    res = mip_repair(state)
    assert res.capacity_feasible
    assert state.capacity_relaxation_gamma == 1.0
    assert state.is_feasible()


def test_a1_single_round_is_partial_but_multiround_restores_feasibility():
    """With a_param=1 only four slack routes can each absorb one displaced
    customer, so one round cannot fix six overloaded routes. It must report
    partial progress honestly; `restore_capacity_feasibility` then finishes
    the job over further rounds."""
    cfg = MipRepairConfig(a_param=1, warm_start=False, time_limit_seconds=5.0)

    one_round = make_overloaded_state(seed=0)
    res1 = mip_repair(one_round, cfg)
    assert res1.capacity_feasible is False
    assert 0.0 < res1.excess_after < res1.excess_before

    multi = make_overloaded_state(seed=0)
    res = restore_capacity_feasibility(multi, cfg)
    assert res.capacity_feasible
    assert res.rounds >= 2
    assert res.excess_before == pytest.approx(90.0)
    assert _per_route_excess(multi) == [0.0] * len(multi.routes)
    _assert_valid_partition(multi)


# --------------------------------------------------------------------------
# Engine: Phase 1 <-> Phase 2 integration
# --------------------------------------------------------------------------


def _engine_for(state: SolverState, **kwargs) -> SolverEngine:
    return SolverEngine(
        state.distance_matrix,
        state.duration_matrix,
        state.demands,
        state.service_times,
        state.vehicle_capacity,
        state.max_shift_duration,
        **kwargs,
    )


def test_engine_phase2_hook_repairs_and_resyncs_phase1():
    state = make_overloaded_state()
    osc = Phase1Oscillator(state, Phase1Config(seed=0))
    assert osc.best_state is None  # overloaded start: nothing feasible yet
    osc.promises_matrix[1, 2] = 5.0  # stale memory from before the repair
    osc.cost_history.extend([1.0, 2.0, 3.0])

    engine = _engine_for(state)
    res = engine.run_phase2(osc, deadline=time.perf_counter() + 5.0)

    assert res is not None and res.capacity_feasible
    assert engine.stats.repair_calls == 1
    assert engine.stats.repairs_restored_feasibility == 1
    # Phase 1 was re-synchronised with the edited state:
    assert np.isinf(osc.promises_matrix).all()
    assert osc.cost_history == []
    assert osc.best_state is not None and osc.best_state.is_feasible()
    assert osc.best_cost == pytest.approx(state.total_cost)


def test_engine_phase2_skips_when_nothing_to_repair_or_no_budget():
    feasible = make_overloaded_state()
    feasible.vehicle_capacity = 200.0
    feasible.evaluate()
    engine = _engine_for(feasible)
    osc = Phase1Oscillator(feasible, Phase1Config(seed=0))
    assert engine.run_phase2(osc, deadline=time.perf_counter() + 5.0) is None

    overloaded = make_overloaded_state()
    engine2 = _engine_for(overloaded)
    osc2 = Phase1Oscillator(overloaded, Phase1Config(seed=0))
    assert engine2.run_phase2(osc2, deadline=time.perf_counter() - 1.0) is None
    assert engine2.stats.repair_calls == 0
    assert overloaded.true_capacity_excess() > 0.0  # untouched


def test_engine_end_to_end_runs_phase2_on_infeasible_phase_exit():
    """Aggressive Phase 1 settings force quick oscillation. Iteration-bounded
    (not time-bounded), seeded, so the path is deterministic on any machine:
    one infeasible-phase exit leaves an overloaded state and Phase 2 repairs it."""
    dist, dur, dem, svc = make_metric_data(30, seed=1)
    cfg = EngineConfig(
        time_budget_seconds=60.0,
        max_iterations=80,
        phase1=Phase1Config(
            stagnation_threshold=3,
            min_stagnation_threshold=1,
            iters_in_infeasible_per_customer=0.5,
            seed=7,
        ),
    )
    engine = SolverEngine(dist, dur, dem, svc, CAP, 1.0e9, config=cfg, penalty_weight=50.0)
    best = engine.solve()
    stats = engine.stats

    assert stats.stopped_by == "max_iterations"
    assert stats.infeasible_phase_exits >= 1
    assert stats.repair_calls >= 1  # Phase 2 actually ran
    assert stats.repairs_restored_feasibility == stats.repair_calls
    assert stats.feasible and best.is_feasible()
    assert best.true_capacity_excess() == 0.0  # never returns a relaxed-capacity state
    _assert_valid_partition(best, n=30)


def test_deadline_aborts_a_long_neighborhood_scan():
    """An expired deadline must short-circuit BEFORE any neighborhood scan.

    (Originally this test timed a slow pure-Python scan against a 20 ms
    deadline. The scan now runs in numba in well under a millisecond, so that
    premise no longer exists; what remains true, and what the engine relies on,
    is that a passed deadline means no scan is started at all.)"""
    import random

    from app.solver import local_search

    dist, dur, dem, svc = make_metric_data(80, seed=0)
    state = SolverState(dist, dur, dem, svc, CAP, 1.0e9, penalty_weight=50.0)
    state.build_initial_solution("savings")
    free = new_promises_matrix(state.n)

    # Sanity: an improving move exists, so a None below can only come from the deadline.
    assert local_search_step(state, free, random.Random(0), state.total_cost) is not None

    calls = []
    real_scan = local_search.scan_best_move
    original = local_search.scan_best_move

    def counting_scan(*args, **kwargs):
        calls.append(1)
        return real_scan(*args, **kwargs)

    local_search.scan_best_move = counting_scan
    try:
        expired = time.perf_counter() - 1.0
        assert local_search_step(state, free, random.Random(0), state.total_cost, deadline=expired) is None
        assert calls == [], "scan ran even though the deadline had already passed"

        live = time.perf_counter() + 60.0
        assert local_search_step(state, free, random.Random(0), state.total_cost, deadline=live) is not None
        assert calls == [1]
    finally:
        local_search.scan_best_move = original


def test_full_neighborhood_scan_stays_in_numba():
    """Performance guard: a FULL scan (every move tabu, so the whole
    neighborhood is walked) at N=200 must take well under 20 ms. It takes
    ~0.3 ms in numba and took ~1.8 s as Python loops, so any reintroduced
    per-candidate Python work fails this decisively."""
    import random

    dist, dur, dem, svc = make_metric_data(200, seed=0)
    state = SolverState(dist, dur, dem, svc, CAP, 1.0e9, penalty_weight=50.0)
    state.build_initial_solution("savings")
    blocked = new_promises_matrix(state.n)
    blocked.fill(-np.inf)

    assert local_search_step(state, blocked, random.Random(0), state.total_cost) is None  # warm-up + all tabu
    timings = []
    for _ in range(10):
        t0 = time.perf_counter()
        assert local_search_step(state, blocked, random.Random(0), state.total_cost) is None
        timings.append(time.perf_counter() - t0)
    assert min(timings) < 0.020, f"full scan took {min(timings) * 1000:.1f} ms at N=200"


def test_engine_honors_time_budget():
    dist, dur, dem, svc = make_metric_data(60, seed=0)
    engine = SolverEngine(dist, dur, dem, svc, CAP, 1.0e9, time_budget_seconds=1.0)
    t0 = time.perf_counter()
    best = engine.solve()
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.1, f"budget 1.0 s but took {elapsed:.2f} s"
    assert engine.stats.stopped_by == "time_budget"
    assert engine.stats.iterations > 0
    assert best.is_feasible()
    _assert_valid_partition(best, n=60)
