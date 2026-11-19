"""
Equivalence tests: the numba neighborhood scan (app/solver/local_search.py)
versus an independent, plain-Python brute force.

The reference enumerates EVERY relocation / swap / 2-opt move, scores each by
full route re-evaluation (`SolverState.penalized_route_cost`, the pre-numba
semantics), derives broken/formed edges by exact set difference, applies the
promises rule, and picks the best. The numba scan must agree on the best delta
for random asymmetric instances -- with and without time windows, with gamma
relaxation, with random promise thresholds, and with single-customer routes
(which exercise route-emptying and depot-edge coincidences).
"""

from __future__ import annotations

import random

import numpy as np
import pytest

from app.solver.local_search import (
    OP_NONE,
    OP_2OPT,
    OP_RELOCATE,
    OP_SWAP,
    _changed_edges,
    apply_move,
    is_tabu,
    local_search_step,
    new_promises_matrix,
    pack_routes,
    scan_best_move,
)
from app.solver.state import SolverState

EPS = 1e-9


# --------------------------------------------------------------------------
# Random instance generation
# --------------------------------------------------------------------------


def random_state(seed: int, with_tw: bool, gamma: float = 1.0) -> SolverState:
    rng = np.random.default_rng(seed)
    n = int(rng.integers(4, 13))
    size = n + 1
    dist = rng.uniform(10, 500, (size, size))  # asymmetric, non-metric on purpose
    dur = rng.uniform(5, 200, (size, size))
    np.fill_diagonal(dist, 0.0)
    np.fill_diagonal(dur, 0.0)
    if seed % 3 == 0:
        dist[0, 0] = 77.0  # a [0, 0] route must still cost 0, never d[0, 0]
    demands = np.zeros(size)
    demands[1:] = rng.integers(1, 9, n)
    service = np.zeros(size)
    service[1:] = rng.uniform(0, 60, n)
    cap = float(rng.integers(8, 20))

    earliest = latest = None
    if with_tw:
        earliest = np.zeros(size)
        latest = np.full(size, np.inf)
        for c in range(1, size):
            if rng.random() < 0.7:
                earliest[c] = rng.uniform(0, 300)
                latest[c] = earliest[c] + rng.uniform(20, 400)

    # Random partition into 1..4 routes (often includes single-customer routes).
    perm = rng.permutation(np.arange(1, size)).tolist()
    n_routes = int(rng.integers(1, min(4, n) + 1))
    cuts = sorted(rng.choice(np.arange(1, n), size=n_routes - 1, replace=False).tolist()) if n_routes > 1 else []
    bounds = [0] + cuts + [n]
    routes = [[0] + perm[a:b] + [0] for a, b in zip(bounds[:-1], bounds[1:])]

    state = SolverState(
        dist, dur, demands, service, cap, 1e9,
        earliest_arrival=earliest, latest_arrival=latest,
        penalty_weight=float(rng.uniform(5, 80)), tw_penalty_weight=float(rng.uniform(1, 30)),
        routes=routes,
    )
    state.capacity_relaxation_gamma = gamma
    state.evaluate()
    return state


def random_promises(state: SolverState, seed: int, density: float) -> np.ndarray:
    rng = np.random.default_rng(seed + 10_000)
    promises = new_promises_matrix(state.n)
    mask = rng.random(promises.shape) < density
    promises[mask] = state.total_cost * rng.uniform(0.2, 1.4, size=int(mask.sum()))
    return promises


# --------------------------------------------------------------------------
# Brute-force reference (pre-numba semantics)
# --------------------------------------------------------------------------


def brute_force_best(state: SolverState, promises: np.ndarray):
    routes = state.routes
    cur = state.total_cost
    best = [-EPS, None]  # (delta, move description)

    def consider(old_region, new_region, slots, move):
        # Every route is scored in its OWN vehicle slot (capacity can differ per slot).
        delta = sum(state.penalized_route_cost(r, sl) for r, sl in zip(new_region, slots)) - sum(
            state.penalized_route_cost(r, sl) for r, sl in zip(old_region, slots)
        )
        if delta >= best[0]:
            return
        _, formed = _changed_edges(old_region, new_region)
        if is_tabu(promises, formed, cur + delta):
            return
        best[0], best[1] = delta, move

    nr = len(routes)
    # relocation (remove, then insert after any slot of the target; empty slots included)
    for r1 in range(nr):
        for i in range(1, len(routes[r1]) - 1):
            c = routes[r1][i]
            removed = routes[r1][:i] + routes[r1][i + 1 :]
            for r2 in range(nr):
                base = routes[r2] if r2 != r1 else removed
                for j in range(len(base) - 1):
                    if r1 == r2 and j == i - 1:
                        continue
                    new_to = base[: j + 1] + [c] + base[j + 1 :]
                    if r1 == r2:
                        consider([routes[r1]], [new_to], [r1], ("reloc", r1, i, r2, j))
                    else:
                        consider([routes[r1], routes[r2]], [removed, new_to], [r1, r2],
                                 ("reloc", r1, i, r2, j))
    # swap
    spots = [(r, p) for r in range(nr) for p in range(1, len(routes[r]) - 1)]
    for a, (r1, p1) in enumerate(spots):
        for r2, p2 in spots[a + 1 :]:
            if r1 == r2:
                new = routes[r1][:]
                new[p1], new[p2] = new[p2], new[p1]
                consider([routes[r1]], [new], [r1], ("swap", r1, p1, r2, p2))
            else:
                n1, n2 = routes[r1][:], routes[r2][:]
                n1[p1], n2[p2] = routes[r2][p2], routes[r1][p1]
                consider([routes[r1], routes[r2]], [n1, n2], [r1, r2], ("swap", r1, p1, r2, p2))
    # 2-opt
    for r in range(nr):
        rt = routes[r]
        for a in range(len(rt) - 3):
            for b in range(a + 2, len(rt) - 1):
                new = rt[: a + 1] + rt[a + 1 : b + 1][::-1] + rt[b + 1 :]
                consider([rt], [new], [r], ("2opt", r, a, r, b))
    return best[0], best[1]


def numba_best(state: SolverState, promises: np.ndarray):
    buf, lens = pack_routes(state.routes)
    scratch = buf.shape[1] + 2
    return scan_best_move(
        buf, lens, state.distance_matrix, state.duration_matrix, state.demands,
        state.service_times, state.earliest_arrival, state.latest_arrival,
        state.has_time_windows, promises, state.effective_capacities(),
        state.shift_limits(), state.enforce_arbzg_breaks, state.penalty_weight,
        state.tw_penalty_weight, state.duration_penalty_weight, float(state.total_cost),
        np.zeros(scratch, dtype=np.int64), np.zeros(scratch, dtype=np.int64),
        state.departure_min, state.departure_max,
    )


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

CASES = [
    # (with_tw, gamma, promise density)
    (False, 1.0, 0.0),
    (False, 1.25, 0.0),
    (False, 1.0, 0.15),
    (True, 1.0, 0.0),
    (True, 1.25, 0.10),
]


@pytest.mark.parametrize("with_tw,gamma,density", CASES)
def test_numba_scan_matches_bruteforce_best_delta(with_tw, gamma, density):
    n_move = n_none = 0
    for seed in range(40):
        state = random_state(seed, with_tw, gamma)
        promises = random_promises(state, seed, density) if density else new_promises_matrix(state.n)
        ref_delta, ref_move = brute_force_best(state, promises)
        op, r1, i1, r2, i2, delta = numba_best(state, promises)

        if ref_move is None:
            assert op == OP_NONE, f"seed {seed}: numba found a move brute force says is impossible"
            n_none += 1
            continue
        assert op != OP_NONE, f"seed {seed}: numba missed improving move {ref_move} ({ref_delta})"
        assert delta == pytest.approx(ref_delta, rel=1e-9, abs=1e-7), f"seed {seed}"
        n_move += 1
    assert n_move > 10, "test exercised too few improving cases"


@pytest.mark.parametrize("with_tw,gamma", [(False, 1.0), (True, 1.0), (True, 1.25)])
def test_reported_cost_equals_true_cost_after_applying_the_move(with_tw, gamma):
    """The delta the scan predicts must equal what SolverState.evaluate() says
    after the move is applied, for every operator type."""
    seen = set()
    for seed in range(60):
        state = random_state(seed, with_tw, gamma)
        result = local_search_step(state, new_promises_matrix(state.n), random.Random(0), state.total_cost)
        if result is None:
            continue
        seen.add(result.op_type)
        state.routes = result.routes
        assert state.evaluate() == pytest.approx(result.cost, rel=1e-9, abs=1e-7)
        # every customer still exactly once
        visited = sorted(c for r in state.routes for c in r[1:-1])
        assert visited == list(range(1, state.n + 1))
    assert {OP_RELOCATE, OP_SWAP}.issubset(seen)


def test_all_three_operators_get_selected_somewhere():
    seen = set()
    for with_tw in (False, True):
        for seed in range(80):
            state = random_state(seed, with_tw)
            op = numba_best(state, new_promises_matrix(state.n))[0]
            seen.add(op)
    assert seen >= {OP_RELOCATE, OP_SWAP, OP_2OPT}


def test_descent_reaches_a_true_local_optimum():
    """Repeatedly applying the numba best move must terminate at a state where
    brute force finds no improving move either, with costs strictly decreasing."""
    for seed in range(15):
        state = random_state(seed, with_tw=(seed % 2 == 0))
        promises = new_promises_matrix(state.n)
        last = state.total_cost
        for _ in range(500):
            res = local_search_step(state, promises, random.Random(0), state.total_cost)
            if res is None:
                break
            state.routes = res.routes
            state.evaluate()
            assert state.total_cost < last - EPS / 2
            last = state.total_cost
        else:
            pytest.fail(f"seed {seed}: no convergence")
        assert brute_force_best(state, promises)[1] is None


def test_tabu_filtering_picks_a_different_move_not_a_violating_one():
    """Block every edge the best move would form: the scan must either pick
    another move or none, and never return a move whose formed edges beat
    the thresholds incorrectly."""
    checked = 0
    for seed in range(40):
        state = random_state(seed, with_tw=False)
        free = new_promises_matrix(state.n)
        first = local_search_step(state, free, random.Random(0), state.total_cost)
        if first is None:
            continue
        blocked = new_promises_matrix(state.n)
        for u, v in first.formed_edges:
            blocked[u, v] = -np.inf  # nothing can ever beat -inf
        second = local_search_step(state, blocked, random.Random(0), state.total_cost)
        if second is not None:
            assert not (second.formed_edges & first.formed_edges)
            assert second.cost >= first.cost - 1e-9  # first was the best available
        checked += 1
    assert checked > 10


def test_scan_handles_degenerate_routes():
    """One customer total; and several single-customer routes."""
    d = np.array([[0.0, 5, 9], [7, 0, 4], [8, 3, 0]])
    solo = SolverState(d, d, np.array([0, 1.0, 1.0]), np.zeros(3), 5.0, 1e9, routes=[[0, 1, 2, 0]])
    solo.evaluate()
    # two customers one route: nothing but a possible relocation/swap exists
    op = numba_best(solo, new_promises_matrix(2))[0]
    assert op in (OP_NONE, OP_RELOCATE, OP_SWAP)

    one = SolverState(d[:2, :2], d[:2, :2], np.array([0, 1.0]), np.zeros(2), 5.0, 1e9, routes=[[0, 1, 0]])
    one.evaluate()
    assert numba_best(one, new_promises_matrix(1))[0] == OP_NONE

    singles = SolverState(d, d, np.array([0, 1.0, 1.0]), np.zeros(3), 5.0, 1e9, routes=[[0, 1, 0], [0, 2, 0]])
    singles.evaluate()
    res = local_search_step(singles, new_promises_matrix(2), None, singles.total_cost)
    if res is not None:  # merging two routes is the only thing that can help
        assert all(len(r) > 2 for r in res.routes)
        singles.routes = res.routes
        assert singles.evaluate() == pytest.approx(res.cost)


def test_apply_move_rejects_unknown_operator():
    with pytest.raises(ValueError):
        apply_move([[0, 1, 0]], 99, 0, 0, 0, 0, 0.0)


def test_depot_edge_coincidences_match_bruteforce():
    """Block every depot edge that would be NEWLY formed (threshold -inf).
    Edges that merely persist -- e.g. relocating the first customer of one
    route to the front of another keeps (0, c) -- must not be blocked. Agreeing
    with the set-difference reference proves the numba scan tells them apart."""
    n_move = n_persist = 0
    for seed in range(80):
        state = random_state(seed, with_tw=(seed % 2 == 1))
        promises = new_promises_matrix(state.n)
        promises[0, :] = -np.inf
        promises[:, 0] = -np.inf
        ref_delta, ref_move = brute_force_best(state, promises)
        op, r1, i1, r2, i2, delta = numba_best(state, promises)
        if ref_move is None:
            assert op == OP_NONE, f"seed {seed}"
            continue
        assert op != OP_NONE, f"seed {seed}: missed {ref_move}"
        assert delta == pytest.approx(ref_delta, rel=1e-9, abs=1e-7), f"seed {seed}"
        n_move += 1
        # did the winning move keep a depot edge that a naive check would block?
        res = apply_move(state.routes, op, r1, i1, r2, i2, 0.0)
        old = {e for rt in state.routes for e in zip(rt[:-1], rt[1:])}
        new = {e for rt in res.routes for e in zip(rt[:-1], rt[1:])}
        n_persist += any(0 in e for e in (old & new) if e != (0, 0))
    assert n_move > 10
    assert n_persist > 5, "scenario never exercised a persisting depot edge"


# ==========================================================================
# Commercial constraints: shift duration, waiting, ArbZG breaks, fixed fleet
# ==========================================================================


def commercial_state(
    seed: int, *, tw=False, shift=False, breaks=False, fleet=False, gamma=1.0
) -> SolverState:
    """Random instance exercising the shift / waiting / break / fleet terms.

    Times are scaled to hours when `breaks` is set so the 6 h and 9 h ArbZG
    thresholds are actually crossed; `max_shift` is set around the routes' own
    median shift so some routes violate it and some do not. With `fleet` the
    state has exactly V vehicle slots with their own capacities, some empty."""
    rng = np.random.default_rng(seed + 500)
    n = int(rng.integers(4, 10))
    size = n + 1
    scale = 40.0 if breaks else 3.0
    dist = rng.uniform(10, 500, (size, size))
    dur = rng.uniform(5, 200, (size, size)) * scale
    np.fill_diagonal(dist, 0.0)
    np.fill_diagonal(dur, 0.0)
    demands = np.zeros(size)
    demands[1:] = rng.integers(1, 9, n)
    service = np.zeros(size)
    service[1:] = rng.uniform(0, 60, n) * scale
    cap = float(rng.integers(8, 20))

    earliest = latest = None
    if tw:  # opening times well after arrival => genuine idle waiting
        earliest = np.zeros(size)
        latest = np.full(size, np.inf)
        for c in range(1, size):
            if rng.random() < 0.7:
                earliest[c] = rng.uniform(0, 400) * scale
                latest[c] = earliest[c] + rng.uniform(20, 500) * scale

    perm = rng.permutation(np.arange(1, size)).tolist()
    n_routes = int(rng.integers(1, min(4, n) + 1))
    cuts = sorted(rng.choice(np.arange(1, n), size=n_routes - 1, replace=False).tolist()) if n_routes > 1 else []
    bounds = [0] + cuts + [n]
    routes = [[0] + perm[a:b] + [0] for a, b in zip(bounds[:-1], bounds[1:])]

    kwargs = {}
    pw = float(rng.uniform(5, 80))
    if fleet:
        # small vans, a strong capacity penalty and at least one empty slot, so
        # that opening an empty vehicle is genuinely the best move in some cases
        v = n_routes + int(rng.integers(1, 3))
        kwargs["route_capacities"] = rng.integers(6, 14, v).astype(float)
        pw = float(rng.uniform(200, 800))
    state = SolverState(
        dist, dur, demands, service, cap, 1e9,
        earliest_arrival=earliest, latest_arrival=latest,
        penalty_weight=pw, tw_penalty_weight=float(rng.uniform(1, 30)),
        duration_penalty_weight=float(rng.uniform(0.5, 20)),
        enforce_arbzg_breaks=breaks, routes=routes, **kwargs,
    )
    if shift:
        shifts = sorted(s for s in state.route_durations if s > 0)
        state.max_shift_duration = float(shifts[len(shifts) // 2] * rng.uniform(0.7, 1.1))
    state.capacity_relaxation_gamma = gamma
    state.evaluate()
    return state


SCENARIOS = {
    "shift": dict(shift=True),
    "shift_breaks": dict(shift=True, breaks=True),
    "waiting_and_shift": dict(tw=True, shift=True),
    "waiting_shift_breaks_gamma": dict(tw=True, shift=True, breaks=True, gamma=1.25),
    "fleet": dict(fleet=True),
    "fleet_everything": dict(fleet=True, tw=True, shift=True, breaks=True),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_numba_scan_matches_bruteforce_with_commercial_terms(name):
    kw = SCENARIOS[name]
    n_move = n_shift_active = n_break_active = n_wait_active = n_into_empty = 0
    for seed in range(30):
        state = commercial_state(seed, **kw)
        promises = random_promises(state, seed, 0.1)
        ref_delta, ref_move = brute_force_best(state, promises)
        op, r1, i1, r2, i2, delta = numba_best(state, promises)

        n_shift_active += state.total_duration_excess > 0
        n_break_active += any(
            w > 21_600 for w in state.route_work_seconds
        ) if state.enforce_arbzg_breaks else 0
        if state.has_time_windows:
            n_wait_active += any(
                state.route_work_seconds[k] > sum(
                    state.duration_matrix[a, b] for a, b in zip(rt[:-1], rt[1:])
                ) + sum(state.service_times[c] for c in rt[1:-1]) + 1e-6
                for k, rt in enumerate(state.routes) if len(rt) > 2
            )
        if ref_move is None:
            assert op == OP_NONE, f"{name} seed {seed}: numba found a move brute force rejects"
            continue
        assert op != OP_NONE, f"{name} seed {seed}: numba missed {ref_move} ({ref_delta})"
        assert delta == pytest.approx(ref_delta, rel=1e-9, abs=1e-6), f"{name} seed {seed}"
        n_move += 1
        if state.fixed_fleet and op == OP_RELOCATE and len(state.routes[r2]) == 2 and r1 != r2:
            n_into_empty += 1

        # predicted cost must equal the true cost once the move is applied
        res = local_search_step(state, promises, None, state.total_cost)
        assert res is not None
        state.routes = res.routes
        assert state.evaluate() == pytest.approx(res.cost, rel=1e-9, abs=1e-6), f"{name} seed {seed}"

    assert n_move > 8, f"{name}: too few improving cases"
    if kw.get("shift"):
        assert n_shift_active > 5, "scenario never produced a shift violation"
    if kw.get("breaks"):
        assert n_break_active > 3, "scenario never crossed the 6 h break threshold"
    if kw.get("tw"):
        assert n_wait_active > 3, "scenario never produced idle waiting"
    if kw.get("fleet"):
        assert n_into_empty > 0, "no move ever opened an empty slot"


def test_shift_penalty_actively_drives_the_scan():
    """A route over its shift limit next to an empty-ish route: the best move
    must reduce the shift excess (this is the 'repair instead of only report'
    behaviour), and with the penalty off it must not."""
    d = np.full((6, 6), 100.0)
    np.fill_diagonal(d, 0.0)
    svc = np.array([0, 1000.0, 1000, 1000, 1000, 1000])
    demands = np.array([0, 1.0, 1, 1, 1, 1])
    kw = dict(routes=[[0, 1, 2, 3, 4, 5, 0], [0, 0]], route_capacities=[10.0, 10.0])
    on = SolverState(d, d, demands, svc, 10.0, 3000.0, duration_penalty_weight=50.0, **kw)
    off = SolverState(d, d, demands, svc, 10.0, 3000.0, duration_penalty_weight=0.0, **kw)
    assert on.total_duration_excess > 0  # 5 x 1000 s service + driving >> 3000 s
    res = local_search_step(on, new_promises_matrix(5), None, on.total_cost)
    assert res is not None
    before = on.total_duration_excess
    on.routes = res.routes
    on.evaluate()
    assert on.total_duration_excess < before  # moved work into the idle vehicle

    res_off = local_search_step(off, new_promises_matrix(5), None, off.total_cost)
    if res_off is not None:  # with the weight off nothing pushes work to the empty slot
        off.routes = res_off.routes
        off.evaluate()
        assert off.total_duration_excess >= before - 1e-9

@pytest.mark.parametrize("with_tw,breaks", [(False, False), (True, False), (True, True)])
def test_mixed_vehicle_shifts_match_bruteforce(with_tw, breaks):
    for seed in range(30):
        state = commercial_state(seed, tw=with_tw, breaks=breaks, fleet=True)
        # Stress unequal limits, including empty vehicle slots and a long-shift van.
        rng = np.random.default_rng(seed + 9000)
        state.route_shift_limits = rng.uniform(
            300., 1000., len(state.routes)
        ) * (40. if breaks else 3.)
        state.evaluate()
        promises = random_promises(state, seed, 0.1)
        ref_delta, ref_move = brute_force_best(state, promises)
        op, _, _, _, _, delta = numba_best(state, promises)
        if ref_move is None:
            assert op == OP_NONE
        else:
            assert op != OP_NONE
            assert delta == pytest.approx(ref_delta, rel=1e-9, abs=1e-6)
            result = local_search_step(state, promises, None, state.total_cost)
            assert result is not None
            state.routes = result.routes
            assert state.evaluate() == pytest.approx(result.cost, rel=1e-9, abs=1e-6)



@pytest.mark.parametrize("breaks", [False, True])
def test_flexible_departure_scan_matches_full_route_evaluation(breaks):
    for seed in range(12):
        state = commercial_state(seed, tw=True, breaks=breaks, fleet=True)
        state.departure_min = 60.
        state.departure_max = 3600.
        state.route_shift_limits = np.random.default_rng(seed + 500).uniform(
            500., 2000., len(state.routes)) * (20. if breaks else 1.)
        state.evaluate()
        promises = random_promises(state, seed, 0.1)
        ref_delta, ref_move = brute_force_best(state, promises)
        op, _, _, _, _, delta = numba_best(state, promises)
        if ref_move is None:
            assert op == OP_NONE
        else:
            assert op != OP_NONE
            assert delta == pytest.approx(ref_delta, rel=1e-9, abs=1e-6)
            result = local_search_step(state, promises, None, state.total_cost)
            assert result is not None
            state.routes = result.routes
            assert state.evaluate() == pytest.approx(result.cost, rel=1e-9, abs=1e-6)
