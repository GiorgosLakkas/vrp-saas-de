"""
Local search for the VRP solver (Phase 1).

Owns:
- The promises matrix (cost-based tabu memory over directed edges).
- Local search operators -- relocation, swap and 2-opt -- whose ENTIRE
  neighborhood scans run inside `@njit(cache=True, nogil=True)` functions over
  padded arrays (`routes_buf`, `route_lens`, `route_loads`, ...). Python only
  packs the routes once per iteration, receives the single best move
  `(op_type, r1, idx1, r2, idx2, delta_cost)`, and applies it once.
- Phase 1 infeasible-space oscillation: a feasible <-> infeasible phase
  controller that relaxes vehicle capacity (gamma) to escape local optima,
  driven by a stagnation counter and a trajectory-slope check.

Delta evaluation (no SolverState cloning, no Python route evaluation per
candidate):
- Distance: O(1) edge deltas. 2-opt uses forward/reverse prefix sums, because
  with an asymmetric matrix every arc inside the reversed segment changes cost.
- Capacity: O(1) change in the (gamma-relaxed) excess of the 1-2 touched routes,
  against the capacity of each route's own vehicle slot.
- Shift duration: without time windows a route's work time is travel + service,
  so its change is O(1) from the duration matrix (prefix sums for 2-opt); the
  ArbZG break and the `max_shift` excess are then applied to the new work time.
- Time windows: lateness and waiting accumulate down a route, so neither can be
  concatenated in O(1). With time windows the delta (time-window violation AND
  shift excess) is exact but computed in numba by re-propagating only the 1-2
  touched routes, and only for candidates that a lower bound cannot already rule
  out. Without time windows this cost is zero.
- Fixed fleet: empty route slots are legal move targets (opening a route) and an
  empty route has zero distance, duration and cost.

Rules (see CLAUDE.md):
- No Euclidean/haversine distance -- read strictly from `distance_matrix[i, j]`
  / `duration_matrix[i, j]` (asymmetric: every delta is directional).
- This module must not call into app/solver/mip_repair.py; orchestration
  between phases lives in app/solver/engine.py.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from typing import Iterable, Optional

import numpy as np
from numba import njit

from app.solver.state import (
    SolverState,
    _best_route_schedule_njit,
    _shift_seconds,
)

Edge = tuple[int, int]
Route = list[int]

_EPS = 1e-9

OP_NONE = 0
OP_RELOCATE = 1
OP_SWAP = 2
OP_2OPT = 3


# --------------------------------------------------------------------------
# Promises matrix (cost-based tabu memory)
# --------------------------------------------------------------------------


def new_promises_matrix(n_nodes: int) -> np.ndarray:
    """An (n_nodes+1) x (n_nodes+1) matrix of cost thresholds, all +inf."""
    size = n_nodes + 1
    return np.full((size, size), np.inf, dtype=np.float64)


def reset_promises_matrix(promises_matrix: np.ndarray) -> None:
    promises_matrix.fill(np.inf)


def record_broken_edges(
    promises_matrix: np.ndarray, broken_edges: Iterable[Edge], cost_before_move: float
) -> None:
    """Record the cost that existed when each edge in `broken_edges` was
    broken, as a threshold future reformations of that edge must beat."""
    for u, v in broken_edges:
        promises_matrix[u, v] = cost_before_move


def is_tabu(promises_matrix: np.ndarray, formed_edges: Iterable[Edge], candidate_cost: float) -> bool:
    """A move is tabu if it reforms an edge whose recorded promise cost is
    not strictly beaten by `candidate_cost`."""
    for u, v in formed_edges:
        threshold = promises_matrix[u, v]
        if threshold != math.inf and candidate_cost >= threshold - _EPS:
            return True
    return False


def build_candidate_neighbors(distance_matrix: np.ndarray, k_neighbors: int) -> np.ndarray:
    """For each node, the indices of its `k_neighbors` nearest nodes by
    directed distance (outgoing edge cost), excluding itself."""
    n = distance_matrix.shape[0]
    k = min(k_neighbors, n - 1)
    neighbors = np.zeros((n, k), dtype=np.int64)
    for i in range(n):
        order = np.argsort(distance_matrix[i])
        order = order[order != i][:k]
        neighbors[i, : len(order)] = order
    return neighbors


# --------------------------------------------------------------------------
# Numba kernels
# --------------------------------------------------------------------------


@njit(cache=True, nogil=True)
def _excess(load, cap):
    if load > cap:
        return load - cap
    return 0.0


@njit(cache=True, nogil=True)
def _shift_excess(work, enforce, max_shift):
    """Shift-length excess over `max_shift` for `work` seconds of work."""
    shift = _shift_seconds(work, enforce)
    if shift > max_shift:
        return shift - max_shift
    return 0.0


@njit(cache=True, nogil=True)
def _blocked(promises, a, b, cost, o1a, o1b, o2a, o2b, o3a, o3b, o4a, o4b):
    """True if the newly formed directed edge (a, b) is tabu at `cost`.

    An edge equal to one of the four `old` edges is not newly formed (it
    existed before the move), so it is never blocked. This mirrors the set
    difference `new_edges - old_edges` exactly, including the depot-edge
    coincidences (e.g. two routes both starting at the depot)."""
    if a == o1a and b == o1b:
        return False
    if a == o2a and b == o2b:
        return False
    if a == o3a and b == o3b:
        return False
    if a == o4a and b == o4b:
        return False
    threshold = promises[a, b]
    if threshold == np.inf:
        return False
    return cost >= threshold - 1e-9


@njit(cache=True, nogil=True)
def _work_tw(seq, n, dur, service, earliest, latest, enforce, departure_min, departure_max, limit, tww, dpw):
    # Reuses the exact kernel SolverState.evaluate() uses, so the delta
    # semantics (waiting, lateness) can never drift from the real objective.
    _, shift, tw, _ = _best_route_schedule_njit(seq[:n], dur, service, earliest, latest, True, enforce,
                                                departure_min, departure_max, limit, tww, dpw)
    return shift, tw


@njit(cache=True, nogil=True)
def _copy_route(buf, r, length, out):
    for k in range(length):
        out[k] = buf[r, k]


@njit(cache=True, nogil=True)
def _copy_without(buf, r, length, skip, out):
    n = 0
    for k in range(length):
        if k != skip:
            out[n] = buf[r, k]
            n += 1
    return n


@njit(cache=True, nogil=True)
def _copy_with_insert(buf, r, length, after, node, out):
    n = 0
    for k in range(length):
        out[n] = buf[r, k]
        n += 1
        if k == after:
            out[n] = node
            n += 1
    return n


@njit(cache=True, nogil=True)
def _copy_relocated_intra(buf, r, length, skip, after, node, out):
    n = 0
    for k in range(length):
        if k != skip:
            out[n] = buf[r, k]
            n += 1
        if k == after:
            out[n] = node
            n += 1
    return n


@njit(cache=True, nogil=True)
def _route_loads(buf, lens, demands):
    loads = np.zeros(lens.shape[0], dtype=np.float64)
    for r in range(lens.shape[0]):
        total = 0.0
        for k in range(1, lens[r] - 1):
            total += demands[buf[r, k]]
        loads[r] = total
    return loads


@njit(cache=True, nogil=True)
def _route_metrics(buf, lens, dur, service, earliest, latest, has_tw, max_shift, enforce,
                   departure_min, departure_max, tww, dpw):
    """Per route: work seconds, time-window violation, shift excess."""
    num_routes = lens.shape[0]
    work = np.zeros(num_routes, dtype=np.float64)
    tws = np.zeros(num_routes, dtype=np.float64)
    exc = np.zeros(num_routes, dtype=np.float64)
    for r in range(num_routes):
        w, shift, t, _ = _best_route_schedule_njit(
            buf[r, : lens[r]], dur, service, earliest, latest, has_tw, enforce,
            departure_min, departure_max, max_shift[r], tww, dpw)
        work[r] = w
        tws[r] = t
        exc[r] = _excess(shift, max_shift[r])
    return work, tws, exc


@njit(cache=True, nogil=True)
def _scan_relocation(
    buf, lens, loads, route_work, route_tw, route_exc, dist, dur, demands, service,
    earliest, latest, has_tw, promises, caps, max_shift, use_dur, enforce,
    pw, tww, dpw, cur_cost, bound, tmp1, tmp2, departure_min, departure_max,
):
    """Best single-customer relocation (same or different route, empty slots
    included). Returns (delta, r1, i, r2, j): move customer buf[r1, i] so it
    follows the node at index j of route r2 (index in the ORIGINAL route; for
    r1 == r2 the customer is removed first and j is never i-1 or i)."""
    num_routes = lens.shape[0]
    best = bound
    b_r1 = -1
    b_i = -1
    b_r2 = -1
    b_j = -1
    for r1 in range(num_routes):
        len1 = lens[r1]
        load1 = loads[r1]
        cap1 = caps[r1]
        w1 = route_work[r1]
        for i in range(1, len1 - 1):
            c = buf[r1, i]
            pred = buf[r1, i - 1]
            succ = buf[r1, i + 1]
            dc = demands[c]
            sc = service[c]
            d_pc = dist[pred, c]
            d_cs = dist[c, succ]
            t_pc = dur[pred, c]
            t_cs = dur[c, succ]
            if len1 > 3:
                bridge = dist[pred, succ]
                bridge_t = dur[pred, succ]
            else:
                bridge = 0.0
                bridge_t = 0.0
            remove_delta = bridge - d_pc - d_cs
            remove_dt = bridge_t - t_pc - t_cs
            pen1_delta = pw * (_excess(load1 - dc, cap1) - _excess(load1, cap1))
            for r2 in range(num_routes):
                len2 = lens[r2]
                if r2 != r1:
                    load2 = loads[r2]
                    w2 = route_work[r2]
                    cap_delta = pen1_delta + pw * (
                        _excess(load2 + dc, caps[r2]) - _excess(load2, caps[r2]))
                    for j in range(0, len2 - 1):
                        u = buf[r2, j]
                        v = buf[r2, j + 1]
                        if len2 > 2:
                            d_uv = dist[u, v]
                            t_uv = dur[u, v]
                        else:  # empty slot: the pseudo-edge (0, 0) costs nothing
                            d_uv = 0.0
                            t_uv = 0.0
                        delta = remove_delta + dist[u, c] + dist[c, v] - d_uv + cap_delta
                        if has_tw:
                            if delta - tww * (route_tw[r1] + route_tw[r2]) \
                                    - dpw * (route_exc[r1] + route_exc[r2]) >= best:
                                continue
                            n1 = _copy_without(buf, r1, len1, i, tmp1)
                            n2 = _copy_with_insert(buf, r2, len2, j, c, tmp2)
                            wk1, tw1 = _work_tw(tmp1, n1, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r1], tww, dpw)
                            wk2, tw2 = _work_tw(tmp2, n2, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r2], tww, dpw)
                            delta += tww * (tw1 + tw2 - route_tw[r1] - route_tw[r2])
                            if use_dur:
                                delta += dpw * (
                                    _excess(wk1, max_shift[r1])
                                    + _excess(wk2, max_shift[r2])
                                    - route_exc[r1] - route_exc[r2])
                        elif use_dur:
                            w1n = w1 + remove_dt - sc
                            w2n = w2 + dur[u, c] + dur[c, v] - t_uv + sc
                            delta += dpw * (
                                _shift_excess(w1n, enforce, max_shift[r1])
                                + _shift_excess(w2n, enforce, max_shift[r2])
                                - route_exc[r1] - route_exc[r2])
                        if delta >= best:
                            continue
                        cand = cur_cost + delta
                        if not (pred == 0 and succ == 0):
                            if _blocked(promises, pred, succ, cand, pred, c, c, succ, u, v, -1, -1):
                                continue
                        if _blocked(promises, u, c, cand, pred, c, c, succ, u, v, -1, -1):
                            continue
                        if _blocked(promises, c, v, cand, pred, c, c, succ, u, v, -1, -1):
                            continue
                        best = delta
                        b_r1 = r1
                        b_i = i
                        b_r2 = r2
                        b_j = j
                else:
                    if len1 < 4:
                        continue
                    for j in range(0, len1 - 1):
                        if j == i - 1 or j == i:
                            continue
                        u = buf[r1, j]
                        v = buf[r1, j + 1]
                        delta = remove_delta + dist[u, c] + dist[c, v] - dist[u, v]
                        if has_tw:
                            if delta - tww * route_tw[r1] - dpw * route_exc[r1] >= best:
                                continue
                            n1 = _copy_relocated_intra(buf, r1, len1, i, j, c, tmp1)
                            wk1, tw1 = _work_tw(tmp1, n1, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r1], tww, dpw)
                            delta += tww * (tw1 - route_tw[r1])
                            if use_dur:
                                delta += dpw * (_excess(wk1, max_shift[r1]) - route_exc[r1])
                        elif use_dur:
                            w1n = w1 + remove_dt + dur[u, c] + dur[c, v] - dur[u, v]
                            delta += dpw * (_shift_excess(w1n, enforce, max_shift[r1]) - route_exc[r1])
                        if delta >= best:
                            continue
                        cand = cur_cost + delta
                        if _blocked(promises, pred, succ, cand, pred, c, c, succ, u, v, -1, -1):
                            continue
                        if _blocked(promises, u, c, cand, pred, c, c, succ, u, v, -1, -1):
                            continue
                        if _blocked(promises, c, v, cand, pred, c, c, succ, u, v, -1, -1):
                            continue
                        best = delta
                        b_r1 = r1
                        b_i = i
                        b_r2 = r1
                        b_j = j
    return best, b_r1, b_i, b_r2, b_j


@njit(cache=True, nogil=True)
def _scan_swap(
    buf, lens, loads, route_work, route_tw, route_exc, dist, dur, demands, service,
    earliest, latest, has_tw, promises, caps, max_shift, use_dur, enforce,
    pw, tww, dpw, cur_cost, bound, tmp1, tmp2, departure_min, departure_max,
):
    """Best exchange of two customers (same or different routes).
    Returns (delta, r1, p1, r2, p2)."""
    num_routes = lens.shape[0]
    best = bound
    b_r1 = -1
    b_p1 = -1
    b_r2 = -1
    b_p2 = -1
    for r1 in range(num_routes):
        len1 = lens[r1]
        load1 = loads[r1]
        cap1 = caps[r1]
        w1 = route_work[r1]
        for p1 in range(1, len1 - 1):
            c1 = buf[r1, p1]
            a1 = buf[r1, p1 - 1]
            b1 = buf[r1, p1 + 1]
            dc1 = demands[c1]
            sc1 = service[c1]
            for r2 in range(r1, num_routes):
                len2 = lens[r2]
                load2 = loads[r2]
                cap2 = caps[r2]
                w2 = route_work[r2]
                start = p1 + 1 if r2 == r1 else 1
                for p2 in range(start, len2 - 1):
                    c2 = buf[r2, p2]
                    a2 = buf[r2, p2 - 1]
                    b2 = buf[r2, p2 + 1]
                    adjacent = (r1 == r2) and (p2 == p1 + 1)
                    if adjacent:
                        delta = dist[a1, c2] + dist[c2, c1] + dist[c1, b2] \
                            - dist[a1, c1] - dist[c1, c2] - dist[c2, b2]
                        dt = dur[a1, c2] + dur[c2, c1] + dur[c1, b2] \
                            - dur[a1, c1] - dur[c1, c2] - dur[c2, b2]
                    else:
                        delta = dist[a1, c2] + dist[c2, b1] + dist[a2, c1] + dist[c1, b2] \
                            - dist[a1, c1] - dist[c1, b1] - dist[a2, c2] - dist[c2, b2]
                        dt = dur[a1, c2] + dur[c2, b1] + dur[a2, c1] + dur[c1, b2] \
                            - dur[a1, c1] - dur[c1, b1] - dur[a2, c2] - dur[c2, b2]
                    dc2 = demands[c2]
                    sc2 = service[c2]
                    if r1 != r2:
                        delta += pw * (
                            _excess(load1 - dc1 + dc2, cap1) + _excess(load2 - dc2 + dc1, cap2)
                            - _excess(load1, cap1) - _excess(load2, cap2))
                    if has_tw:
                        if r1 == r2:
                            if delta - tww * route_tw[r1] - dpw * route_exc[r1] >= best:
                                continue
                            _copy_route(buf, r1, len1, tmp1)
                            tmp1[p1] = c2
                            tmp1[p2] = c1
                            wk1, tw1 = _work_tw(tmp1, len1, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r1], tww, dpw)
                            delta += tww * (tw1 - route_tw[r1])
                            if use_dur:
                                delta += dpw * (_excess(wk1, max_shift[r1]) - route_exc[r1])
                        else:
                            if delta - tww * (route_tw[r1] + route_tw[r2]) \
                                    - dpw * (route_exc[r1] + route_exc[r2]) >= best:
                                continue
                            _copy_route(buf, r1, len1, tmp1)
                            tmp1[p1] = c2
                            _copy_route(buf, r2, len2, tmp2)
                            tmp2[p2] = c1
                            wk1, tw1 = _work_tw(tmp1, len1, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r1], tww, dpw)
                            wk2, tw2 = _work_tw(tmp2, len2, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r2], tww, dpw)
                            delta += tww * (tw1 + tw2 - route_tw[r1] - route_tw[r2])
                            if use_dur:
                                delta += dpw * (
                                    _excess(wk1, max_shift[r1])
                                    + _excess(wk2, max_shift[r2])
                                    - route_exc[r1] - route_exc[r2])
                    elif use_dur:
                        if r1 == r2:
                            delta += dpw * (_shift_excess(w1 + dt, enforce, max_shift[r1]) - route_exc[r1])
                        else:
                            # time-only part of the exchange for each route (non-adjacent form)
                            t1 = dur[a1, c2] + dur[c2, b1] - dur[a1, c1] - dur[c1, b1]
                            t2 = dur[a2, c1] + dur[c1, b2] - dur[a2, c2] - dur[c2, b2]
                            delta += dpw * (
                                _shift_excess(w1 + t1 + sc2 - sc1, enforce, max_shift[r1])
                                + _shift_excess(w2 + t2 + sc1 - sc2, enforce, max_shift[r2])
                                - route_exc[r1] - route_exc[r2])
                    if delta >= best:
                        continue
                    cand = cur_cost + delta
                    if adjacent:
                        if _blocked(promises, a1, c2, cand, a1, c1, c1, c2, c2, b2, -1, -1):
                            continue
                        if _blocked(promises, c2, c1, cand, a1, c1, c1, c2, c2, b2, -1, -1):
                            continue
                        if _blocked(promises, c1, b2, cand, a1, c1, c1, c2, c2, b2, -1, -1):
                            continue
                    else:
                        if _blocked(promises, a1, c2, cand, a1, c1, c1, b1, a2, c2, c2, b2):
                            continue
                        if _blocked(promises, c2, b1, cand, a1, c1, c1, b1, a2, c2, c2, b2):
                            continue
                        if _blocked(promises, a2, c1, cand, a1, c1, c1, b1, a2, c2, c2, b2):
                            continue
                        if _blocked(promises, c1, b2, cand, a1, c1, c1, b1, a2, c2, c2, b2):
                            continue
                    best = delta
                    b_r1 = r1
                    b_p1 = p1
                    b_r2 = r2
                    b_p2 = p2
    return best, b_r1, b_p1, b_r2, b_p2


@njit(cache=True, nogil=True)
def _scan_2opt(
    buf, lens, loads, route_work, route_tw, route_exc, dist, dur, demands, service,
    earliest, latest, has_tw, promises, caps, max_shift, use_dur, enforce,
    pw, tww, dpw, cur_cost, bound, tmp1, tmp2, departure_min, departure_max,
):
    """Best intra-route 2-opt: break edges (a, a+1) and (b, b+1), reverse the
    segment a+1..b. Returns (delta, r, a, r, b).

    Forward/reverse prefix sums (of distance AND duration) give the exact cost
    of the reversed segment in O(1) even though the matrices are asymmetric."""
    num_routes = lens.shape[0]
    max_len = buf.shape[1]
    fwd = np.zeros(max_len + 1, dtype=np.float64)
    bwd = np.zeros(max_len + 1, dtype=np.float64)
    tfwd = np.zeros(max_len + 1, dtype=np.float64)
    tbwd = np.zeros(max_len + 1, dtype=np.float64)
    best = bound
    b_r = -1
    b_a = -1
    b_b = -1
    for r in range(num_routes):
        length = lens[r]
        if length < 5:
            continue
        w = route_work[r]
        for k in range(length - 1):
            fwd[k + 1] = fwd[k] + dist[buf[r, k], buf[r, k + 1]]
            bwd[k + 1] = bwd[k] + dist[buf[r, k + 1], buf[r, k]]
            tfwd[k + 1] = tfwd[k] + dur[buf[r, k], buf[r, k + 1]]
            tbwd[k + 1] = tbwd[k] + dur[buf[r, k + 1], buf[r, k]]
        for a in range(0, length - 3):
            ra = buf[r, a]
            ra1 = buf[r, a + 1]
            for b in range(a + 2, length - 1):
                rb = buf[r, b]
                rb1 = buf[r, b + 1]
                delta = dist[ra, rb] + dist[ra1, rb1] + (bwd[b] - bwd[a + 1]) \
                    - dist[ra, ra1] - dist[rb, rb1] - (fwd[b] - fwd[a + 1])
                if has_tw:
                    if delta - tww * route_tw[r] - dpw * route_exc[r] >= best:
                        continue
                    _copy_route(buf, r, length, tmp1)
                    lo = a + 1
                    hi = b
                    while lo < hi:
                        tmp = tmp1[lo]
                        tmp1[lo] = tmp1[hi]
                        tmp1[hi] = tmp
                        lo += 1
                        hi -= 1
                    wk1, tw1 = _work_tw(tmp1, length, dur, service, earliest, latest, enforce, departure_min, departure_max, max_shift[r], tww, dpw)
                    delta += tww * (tw1 - route_tw[r])
                    if use_dur:
                        delta += dpw * (_excess(wk1, max_shift[r]) - route_exc[r])
                elif use_dur:
                    dt = dur[ra, rb] + dur[ra1, rb1] + (tbwd[b] - tbwd[a + 1]) \
                        - dur[ra, ra1] - dur[rb, rb1] - (tfwd[b] - tfwd[a + 1])
                    delta += dpw * (_shift_excess(w + dt, enforce, max_shift[r]) - route_exc[r])
                if delta >= best:
                    continue
                cand = cur_cost + delta
                if _blocked(promises, ra, rb, cand, ra, ra1, rb, rb1, -1, -1, -1, -1):
                    continue
                if _blocked(promises, ra1, rb1, cand, ra, ra1, rb, rb1, -1, -1, -1, -1):
                    continue
                reversed_blocked = False
                for k in range(a + 1, b):
                    if _blocked(promises, buf[r, k + 1], buf[r, k], cand, -1, -1, -1, -1, -1, -1, -1, -1):
                        reversed_blocked = True
                        break
                if reversed_blocked:
                    continue
                best = delta
                b_r = r
                b_a = a
                b_b = b
    return best, b_r, b_a, b_r, b_b


@njit(cache=True, nogil=True)
def scan_best_move(
    buf, lens, dist, dur, demands, service, earliest, latest, has_tw,
    promises, caps, max_shift, enforce, pw, tww, dpw, cur_cost, tmp1, tmp2,
    departure_min=0.0, departure_max=0.0,
):
    """Scan the whole relocation, swap and 2-opt neighborhoods and return the
    single best strictly-improving, non-tabu move as
    (op_type, r1, idx1, r2, idx2, delta_cost); op_type == OP_NONE if none.

    `caps` holds the (gamma-relaxed) capacity of each route slot."""
    # Accept the legacy scalar as well as an array of vehicle-slot limits.
    shift_limits = np.asarray(max_shift).reshape(-1)
    if shift_limits.size == 1:
        shift_limits = np.full(lens.shape[0], shift_limits[0], dtype=np.float64)
    use_dur = np.any(shift_limits < 1.0e8)
    loads = _route_loads(buf, lens, demands)
    route_work, route_tw, route_exc = _route_metrics(
        buf, lens, dur, service, earliest, latest, has_tw, shift_limits, enforce,
        departure_min, departure_max, tww, dpw)
    best = -1e-9
    op = 0
    o_r1 = -1
    o_i1 = -1
    o_r2 = -1
    o_i2 = -1

    d, r1, i1, r2, i2 = _scan_relocation(
        buf, lens, loads, route_work, route_tw, route_exc, dist, dur, demands, service,
        earliest, latest, has_tw, promises, caps, shift_limits, use_dur, enforce,
        pw, tww, dpw, cur_cost, best, tmp1, tmp2, departure_min, departure_max)
    if r1 >= 0:
        best = d
        op = 1
        o_r1 = r1
        o_i1 = i1
        o_r2 = r2
        o_i2 = i2

    d, r1, i1, r2, i2 = _scan_swap(
        buf, lens, loads, route_work, route_tw, route_exc, dist, dur, demands, service,
        earliest, latest, has_tw, promises, caps, shift_limits, use_dur, enforce,
        pw, tww, dpw, cur_cost, best, tmp1, tmp2, departure_min, departure_max)
    if r1 >= 0:
        best = d
        op = 2
        o_r1 = r1
        o_i1 = i1
        o_r2 = r2
        o_i2 = i2

    d, r1, i1, r2, i2 = _scan_2opt(
        buf, lens, loads, route_work, route_tw, route_exc, dist, dur, demands, service,
        earliest, latest, has_tw, promises, caps, shift_limits, use_dur, enforce,
        pw, tww, dpw, cur_cost, best, tmp1, tmp2, departure_min, departure_max)
    if r1 >= 0:
        best = d
        op = 3
        o_r1 = r1
        o_i1 = i1
        o_r2 = r2
        o_i2 = i2

    if op == 0:
        return 0, -1, -1, -1, -1, 0.0
    return op, o_r1, o_i1, o_r2, o_i2, best


# --------------------------------------------------------------------------
# Python glue: pack routes once, scan in numba, apply the single best move
# --------------------------------------------------------------------------


def _edges_of(route: Route) -> set[Edge]:
    # (0, 0) is the pseudo-edge of an empty route slot, not a real arc.
    return {e for e in zip(route[:-1], route[1:]) if e != (0, 0)}


def _changed_edges(old_routes: list[Route], new_routes: list[Route]) -> tuple[set[Edge], set[Edge]]:
    old_edges: set[Edge] = set()
    new_edges: set[Edge] = set()
    for r in old_routes:
        old_edges |= _edges_of(r)
    for r in new_routes:
        new_edges |= _edges_of(r)
    return old_edges - new_edges, new_edges - old_edges


@dataclass
class MoveResult:
    routes: list[Route]
    cost: float
    broken_edges: set[Edge]
    formed_edges: set[Edge]
    op_type: int = OP_NONE


def pack_routes(routes: list[Route]) -> tuple[np.ndarray, np.ndarray]:
    """Padded (R, max_len) int64 buffer of routes (depot at both ends) and the
    int64 vector of true route lengths."""
    lens = np.fromiter((len(r) for r in routes), dtype=np.int64, count=len(routes))
    buf = np.zeros((len(routes), int(lens.max())), dtype=np.int64)
    for r, route in enumerate(routes):
        buf[r, : len(route)] = route
    return buf, lens


def apply_move(
    routes: list[Route], op: int, r1: int, i1: int, r2: int, i2: int, cost: float,
    keep_empty: bool = False,
) -> MoveResult:
    """Apply one move (as returned by `scan_best_move`) to a copy of `routes`.

    Emptied routes are dropped unless `keep_empty` (fixed fleet: every route is
    a vehicle slot and an empty one is `[0, 0]`)."""
    new_routes = routes[:]
    if op == OP_RELOCATE:
        old = routes[r1]
        c = old[i1]
        if r1 == r2:
            new: Route = []
            for k, node in enumerate(old):
                if k != i1:
                    new.append(node)
                if k == i2:
                    new.append(c)
            old_region, new_region = [old], [new]
            new_routes[r1] = new
        else:
            new1 = old[:i1] + old[i1 + 1 :]
            target = routes[r2]
            new2 = target[: i2 + 1] + [c] + target[i2 + 1 :]
            old_region, new_region = [old, target], [new1, new2]
            new_routes[r1], new_routes[r2] = new1, new2
    elif op == OP_SWAP:
        old1, old2 = routes[r1], routes[r2]
        if r1 == r2:
            new = old1[:]
            new[i1], new[i2] = new[i2], new[i1]
            old_region, new_region = [old1], [new]
            new_routes[r1] = new
        else:
            new1, new2 = old1[:], old2[:]
            new1[i1], new2[i2] = old2[i2], old1[i1]
            old_region, new_region = [old1, old2], [new1, new2]
            new_routes[r1], new_routes[r2] = new1, new2
    elif op == OP_2OPT:
        old = routes[r1]
        new = old[: i1 + 1] + old[i1 + 1 : i2 + 1][::-1] + old[i2 + 1 :]
        old_region, new_region = [old], [new]
        new_routes[r1] = new
    else:
        raise ValueError(f"unknown op_type {op}")

    broken, formed = _changed_edges(old_region, new_region)
    if not keep_empty:
        new_routes = [r for r in new_routes if len(r) > 2]  # drop emptied routes
    return MoveResult(new_routes, cost, broken, formed, op)


def local_search_step(
    state: SolverState,
    promises_matrix: np.ndarray,
    rng: Optional[random.Random],
    current_cost: float,
    deadline: Optional[float] = None,
) -> Optional[MoveResult]:
    """Scan the three neighborhoods in numba and return the single best
    strictly-improving, non-tabu move (applied to a copy of the routes), or
    None if there is none.

    `rng` is accepted for API compatibility; the scan is deterministic
    (best-improvement). `deadline` (absolute time.perf_counter()) is checked
    before scanning; one scan costs milliseconds even at hundreds of nodes."""
    if deadline is not None and time.perf_counter() > deadline:
        return None
    routes = state.routes
    if not routes:
        return None

    buf, lens = pack_routes(routes)
    scratch = buf.shape[1] + 2
    op, r1, i1, r2, i2, delta = scan_best_move(
        buf, lens,
        state.distance_matrix, state.duration_matrix, state.demands, state.service_times,
        state.earliest_arrival, state.latest_arrival, state.has_time_windows,
        promises_matrix, state.effective_capacities(), state.shift_limits(),
        state.enforce_arbzg_breaks, state.penalty_weight, state.tw_penalty_weight,
        state.duration_penalty_weight, float(current_cost),
        np.zeros(scratch, dtype=np.int64), np.zeros(scratch, dtype=np.int64),
        state.departure_min, state.departure_max,
    )
    if op == OP_NONE:
        return None
    return apply_move(
        routes, op, r1, i1, r2, i2, current_cost + delta, keep_empty=state.fixed_fleet)


# --------------------------------------------------------------------------
# Phase 1: feasible / infeasible oscillation with stagnation + slope
# triggers, and gamma capacity relaxation.
# --------------------------------------------------------------------------


@dataclass
class Phase1Config:
    stagnation_threshold: int = 300
    """Iterations without a new best solution before considering a
    transition into infeasible space."""

    slope_window: int = 50
    """Lookback window (iterations) for the trajectory slope check."""

    slope_threshold: float = 1e-3
    """Minimum (magnitude of) improvement slope. If the recent trajectory
    is still improving at least this fast, the transition to infeasible
    space is suppressed even past `stagnation_threshold`."""

    gamma_gentle_range: tuple[float, float] = (1.02, 1.08)
    """Range for a gentle capacity relaxation (light diversification)."""

    gamma_deep: float = 1.25
    """Capacity relaxation for a deep local-optimum escape."""

    gamma_deep_probability: float = 0.7
    """Probability of sampling `gamma_deep` over the gentle range."""

    iters_in_infeasible_per_customer: float = 2.0
    """`iters_in_infeasible = round(this * N)` customers."""

    stagnation_threshold_shrink_factor: float = 1.0 / 3.0
    """After the first feasible->infeasible transition, the stagnation
    threshold is shrunk by this factor (the search now knows how to
    escape, so it need not wait as long before trying again)."""

    min_stagnation_threshold: int = 25

    seed: Optional[int] = None


class Phase1Oscillator:
    """Drives Phase 1 local search through feasible/infeasible oscillation.

    Call `.step()` repeatedly (or `.run(max_iterations)`), then read
    `.best_state` for the best feasible solution found.
    """

    def __init__(self, state: SolverState, config: Optional[Phase1Config] = None) -> None:
        self.state = state
        self.config = config or Phase1Config()
        self.rng = random.Random(self.config.seed)

        self.promises_matrix = new_promises_matrix(state.n)

        self.phase: str = "feasible"
        self.cost_history: list[float] = []
        self.iterations_since_improvement: int = 0
        self.infeasible_iters_remaining: int = 0
        self.transition_count: int = 0
        self.iteration: int = 0
        self.last_transition_iteration: Optional[int] = None

        self.current_stagnation_threshold = self.config.stagnation_threshold

        if not math.isfinite(state.total_cost):
            state.evaluate()

        self.best_state: Optional[SolverState] = state.copy() if state.is_feasible() else None
        self.best_cost: float = self.best_state.total_cost if self.best_state else math.inf

    # -- promises matrix -------------------------------------------------

    def reset_promises(self) -> None:
        reset_promises_matrix(self.promises_matrix)

    # -- slope / stagnation trigger --------------------------------------

    def _record_cost(self, cost: float) -> None:
        self.cost_history.append(cost)
        if len(self.cost_history) > self.config.slope_window:
            self.cost_history.pop(0)

    def trajectory_slope(self) -> float:
        """Least-squares slope of recent total_cost over iteration index.

        Negative = improving (cost decreasing). Returns 0.0 when there is
        not yet enough history to estimate a trend.
        """
        if len(self.cost_history) < 2:
            return 0.0
        xs = np.arange(len(self.cost_history), dtype=np.float64)
        ys = np.asarray(self.cost_history, dtype=np.float64)
        slope, _ = np.polyfit(xs, ys, 1)
        return float(slope)

    def should_transition_to_infeasible(self) -> bool:
        if self.phase != "feasible":
            return False
        if self.iterations_since_improvement < self.current_stagnation_threshold:
            return False
        slope = self.trajectory_slope()
        # Still improving faster than the threshold -> suppress transition.
        if slope <= -abs(self.config.slope_threshold):
            return False
        return True

    # -- gamma sampling ----------------------------------------------------

    def _sample_gamma(self) -> float:
        if self.rng.random() < self.config.gamma_deep_probability:
            return self.config.gamma_deep
        lo, hi = self.config.gamma_gentle_range
        return self.rng.uniform(lo, hi)

    # -- phase transitions -------------------------------------------------

    def transition_to_infeasible(self) -> None:
        self.phase = "infeasible"
        self.state.capacity_relaxation_gamma = self._sample_gamma()
        self.state.evaluate()
        self.infeasible_iters_remaining = max(
            1, round(self.config.iters_in_infeasible_per_customer * max(self.state.n, 1))
        )
        self.reset_promises()
        self.transition_count += 1
        self.last_transition_iteration = self.iteration
        if self.transition_count == 1:
            self.current_stagnation_threshold = max(
                self.config.min_stagnation_threshold,
                round(self.config.stagnation_threshold * self.config.stagnation_threshold_shrink_factor),
            )

    def transition_to_feasible(self) -> None:
        self.phase = "feasible"
        self.state.capacity_relaxation_gamma = 1.0
        self.state.evaluate()
        self.reset_promises()
        self.iterations_since_improvement = 0
        self.last_transition_iteration = self.iteration

    # -- external mutation (Phase 2 hand-off) ------------------------------

    def sync_after_external_change(self) -> bool:
        """Re-synchronise after another phase (MIP repair, orchestrated by
        app/solver/engine.py) mutated `self.state` in place.

        The edit is a discontinuity in the search trajectory, so: recompute
        the state, wipe the promises matrix (its thresholds refer to
        solutions that no longer exist), drop the slope history, and adopt
        the state as the new global best if it is truly feasible and
        better. Returns True if a new global best was recorded.
        """
        self.state.evaluate()
        self.reset_promises()
        self.cost_history.clear()
        if self.state.is_feasible() and self.state.total_cost < self.best_cost - _EPS:
            self.best_cost = self.state.total_cost
            self.best_state = self.state.copy()
            self.iterations_since_improvement = 0
            return True
        return False

    # -- main loop -----------------------------------------------------

    def step(self, deadline: Optional[float] = None) -> bool:
        """One local-search iteration. `deadline` is an optional absolute
        time.perf_counter() value; if already passed, no scan is made."""
        self.iteration += 1
        current_cost = self.state.total_cost

        result = local_search_step(
            self.state, self.promises_matrix, self.rng, current_cost, deadline
        )
        applied = result is not None

        if applied:
            record_broken_edges(self.promises_matrix, result.broken_edges, current_cost)
            self.state.routes = result.routes
            self.state.canonicalize_routes()  # no-op unless fixed fleet
            self.state.evaluate()

        current_cost = self.state.total_cost
        self._record_cost(current_cost)

        found_new_best = False
        if self.state.is_feasible() and current_cost < self.best_cost - _EPS:
            self.best_cost = current_cost
            self.best_state = self.state.copy()
            found_new_best = True

        if found_new_best:
            self.iterations_since_improvement = 0
            self.reset_promises()
        else:
            self.iterations_since_improvement += 1

        if self.phase == "feasible":
            if self.should_transition_to_infeasible():
                self.transition_to_infeasible()
        else:
            self.infeasible_iters_remaining -= 1
            if self.infeasible_iters_remaining <= 0:
                self.transition_to_feasible()

        return applied

    def run(self, max_iterations: int) -> SolverState:
        for _ in range(max_iterations):
            self.step()
        return self.best_state if self.best_state is not None else self.state


def run_local_search(
    state: SolverState,
    promises_matrix: Optional[np.ndarray] = None,
    allow_infeasible: bool = True,
    max_iterations: int = 500,
    config: Optional[Phase1Config] = None,
) -> SolverState:
    """Convenience entry point: run Phase 1 oscillating local search on
    `state` for `max_iterations` and return the best feasible solution
    found (or the final state if none was feasible).

    `promises_matrix` is accepted for API compatibility but Phase1Oscillator
    owns and manages its own matrix internally; pass one in only if you
    want to seed it with existing promises.
    """
    oscillator = Phase1Oscillator(state, config=config)
    if promises_matrix is not None:
        oscillator.promises_matrix = promises_matrix
    if not allow_infeasible:
        oscillator.current_stagnation_threshold = 10**9  # effectively never transition
    return oscillator.run(max_iterations)
