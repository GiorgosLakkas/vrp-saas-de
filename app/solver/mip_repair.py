"""
Phase 2 micro-surgery MIP repair for the VRP solver.

Restores capacity feasibility after Phase 1's infeasible phase by solving a
small Mixed-Integer Program that relocates at most `a_param` (1 or 2)
customers out of, and into, each route -- so the core route structure is
preserved.

Pipeline (see `mip_repair`):
  1. `precompute_cost_benefit`: for every customer i, the exact removal
     saving S_i, and for every other route r the minimum insertion cost
     C_{i,r} and its optimal insertion index pos_{i,r}. (numba @njit)
  2. `_build_model`: assemble the HiGHS MIP in sparse column-wise form
     and hand it over in a single `passModel` call.
  3. Solve with `highspy` and parse the binaries x_i / y_{i,r}.
  4. `_apply_moves`: deterministically extract the selected customers and
     insert them at their pre-computed positions, then recompute exact
     loads and costs via `SolverState.evaluate()`.

Rules (see CLAUDE.md):
- MIP solving uses `highspy` (HiGHS) exclusively; no commercial solvers.
- All costs come from `state.distance_matrix[i, j]` -- never from
  coordinates. Matrices may be asymmetric: every insertion/removal cost
  below is directional.
- This module must not call into app/solver/local_search.py; orchestration
  between phases lives in app/solver/engine.py.

Latency / quality trade-off (measured on 60-node, 610-binary models): the
LP bound is nearly tight and B&B needs ~1 node, but HiGHS needs ~150-300 ms
to *find* the near-optimal distance-improving rearrangement. Within a
~50-100 ms budget the returned solution is therefore essentially the greedy
warm-start incumbent (feasible, few moves); proven optimality needs more
time. Phase 1 local search recovers the remaining distance afterwards.

Scope note: the MIP restores *capacity* feasibility, which is what the
infeasible phase relaxes. Time windows and shift duration are not MIP
constraints; they remain reflected in `state.evaluate()` / `is_feasible()`
after the update, and `MipRepairResult` reports capacity separately.
"""

from __future__ import annotations

import itertools
import math
import time
from dataclasses import dataclass, field
from typing import Optional

import highspy
import numpy as np
from numba import njit

from app.solver.state import DEPOT, SolverState

_TOL = 1e-6


# --------------------------------------------------------------------------
# Configuration / result types
# --------------------------------------------------------------------------


@dataclass
class MipRepairConfig:
    a_param: int = 2
    """Max customers removed from, and max inserted into, any one route per
    MIP round. Strictly 1 or 2 so the core route structure is preserved."""

    time_limit_seconds: float = 0.05
    """HiGHS time limit for one MIP solve. Default 50 ms keeps a full
    `mip_repair` call under 100 ms. With `warm_start` on, the solver always
    holds a feasible incumbent, so hitting this limit (status
    "time_limit") is the normal anytime outcome, not a failure -- success
    is `MipRepairResult.capacity_feasible`."""

    penalty_multiplier: float = 10_000.0
    """Weight on the excess variables. Combined with `max_cost_scale`, it
    makes one unit of residual overload cost more than any possible routing
    gain, so the solver drives excess to zero whenever that is possible."""

    max_rounds: int = 5
    """Max MIP rounds in `restore_capacity_feasibility`."""

    escalate_a_param: bool = True
    """If a round with a_param=1 makes no progress, retry with a_param=2."""

    mip_rel_gap: float = 1e-4

    warm_start: bool = True
    """Seed HiGHS with a greedy feasible incumbent (see `_greedy_warm_start`).
    Together with the time limit this makes the solve *anytime*: feasibility
    is available from t=0 and HiGHS improves the routing distance for
    whatever budget remains. Set False (and raise `time_limit_seconds`) to
    solve the MIP cold, to optimality."""

    threads: int = 1
    """HiGHS thread count. Kept at 1: the models are tiny, and HiGHS binds
    its thread pool once per process, so it must stay constant across calls."""

    random_seed: int = 0

    def __post_init__(self) -> None:
        if self.a_param not in (1, 2):
            raise ValueError(f"a_param must be 1 or 2, got {self.a_param!r}")


@dataclass
class Move:
    customer: int
    from_route: int
    to_route: int
    insert_after_index: int
    """Index into the *original* `to_route` after which the customer is
    inserted. Route indices refer to `state.routes` before the update."""


@dataclass
class MipRepairResult:
    status: str
    """One of: optimal, time_limit, already_feasible, no_target_routes,
    no_solution, rolled_back."""

    applied: bool = False
    excess_before: float = 0.0
    excess_after: float = 0.0
    capacity_feasible: bool = False
    moves: list[Move] = field(default_factory=list)
    objective: Optional[float] = None
    num_cols: int = 0
    num_rows: int = 0
    solve_seconds: float = 0.0
    total_seconds: float = 0.0
    rounds: int = 1
    warm_started: bool = False


# --------------------------------------------------------------------------
# Step 1: pre-computed cost-benefit analysis (numba)
# --------------------------------------------------------------------------


@dataclass
class CostBenefit:
    customers: np.ndarray
    """Customer ids, in route order."""
    route_of: np.ndarray
    """route_of[i] = index of the route currently serving customer i."""
    savings: np.ndarray
    """savings[i] = S_i: distance saved by removing i and bridging its
    predecessor to its successor."""
    insertion_cost: np.ndarray
    """insertion_cost[i, r] = C_{i,r}: minimum added distance of inserting
    i into route r. +inf where r == route_of[i]."""
    insertion_pos: np.ndarray
    """insertion_pos[i, r] = pos_{i,r}: i goes after route r's node at this
    index. -1 where r == route_of[i]."""


@njit(cache=True)
def _cost_benefit_kernel(
    flat: np.ndarray, offsets: np.ndarray, distance_matrix: np.ndarray, n_nodes: int
):
    num_routes = offsets.shape[0] - 1
    route_of = np.full(n_nodes, -1, dtype=np.int64)
    savings = np.zeros(n_nodes, dtype=np.float64)
    insertion_cost = np.full((n_nodes, num_routes), np.inf, dtype=np.float64)
    insertion_pos = np.full((n_nodes, num_routes), -1, dtype=np.int64)

    # S_i: bridge predecessor -> successor over customer i.
    for r in range(num_routes):
        start = offsets[r]
        end = offsets[r + 1]
        for k in range(start + 1, end - 1):
            i = flat[k]
            pred = flat[k - 1]
            succ = flat[k + 1]
            route_of[i] = r
            savings[i] = (
                distance_matrix[pred, i]
                + distance_matrix[i, succ]
                - distance_matrix[pred, succ]
            )

    # C_{i,r} / pos_{i,r}: cheapest edge (a, b) of route r to splice i into.
    for r in range(num_routes):
        start = offsets[r]
        end = offsets[r + 1]
        for i in range(1, n_nodes):
            if route_of[i] < 0 or route_of[i] == r:
                continue
            best = np.inf
            best_pos = -1
            for k in range(start, end - 1):
                a = flat[k]
                b = flat[k + 1]
                cost = distance_matrix[a, i] + distance_matrix[i, b] - distance_matrix[a, b]
                if cost < best:
                    best = cost
                    best_pos = k - start
            insertion_cost[i, r] = best
            insertion_pos[i, r] = best_pos

    return route_of, savings, insertion_cost, insertion_pos


def precompute_cost_benefit(state: SolverState) -> CostBenefit:
    """Compute S_i, C_{i,r} and pos_{i,r} for every customer / route."""
    routes = state.routes
    flat = np.fromiter(itertools.chain.from_iterable(routes), dtype=np.int64)
    lengths = np.fromiter((len(r) for r in routes), dtype=np.int64, count=len(routes))
    offsets = np.zeros(len(routes) + 1, dtype=np.int64)
    np.cumsum(lengths, out=offsets[1:])

    route_of, savings, ins_cost, ins_pos = _cost_benefit_kernel(
        flat, offsets, state.distance_matrix, state.n + 1
    )
    customers = flat[flat != DEPOT]
    return CostBenefit(customers, route_of, savings, ins_cost, ins_pos)


# --------------------------------------------------------------------------
# Step 2: HiGHS MIP formulation
# --------------------------------------------------------------------------


@dataclass
class _Model:
    lp: "highspy.HighsLp"
    num_x: int
    num_y: int
    num_routes: int
    y_customer_idx: np.ndarray
    y_route: np.ndarray
    cust: np.ndarray
    kof: np.ndarray
    """kof[customer id] = index k of that customer's x_k column."""
    ycol: np.ndarray
    """ycol[k, r] = column of y_{cust[k], r}; -1 where r is its own route."""


def _build_model(
    state: SolverState, cb: CostBenefit, a_param: int, penalty_multiplier: float
) -> _Model:
    """Assemble the MIP.

    Columns:  x_i (m, binary) | y_{i,r} (ny, binary) | e_r (R, continuous >= 0)
    Rows:     consistency (m, ==0) | capacity (R) | removal limit (R)
              | insertion limit (R)

        min  sum C_{i,r} y_{i,r} - sum S_i x_i + P * max_cost_scale * sum e_r
        s.t. sum_{r != r(i)} y_{i,r} - x_i == 0                         (each i)
             -sum_{i in r} d_i x_i + sum_{j not in r} d_j y_{j,r} - e_r
                                         <= Capacity - Load_r           (each r)
             sum_{i in r} x_i <= a ;  sum_{j not in r} y_{j,r} <= a     (each r)
    """
    routes = state.routes
    num_routes = len(routes)
    cust = cb.customers
    m = cust.shape[0]
    rt = cb.route_of[cust]
    dem = state.demands[cust]

    # y_{i,r} exists only for r != r(i): a customer is never re-inserted
    # into the route it was removed from.
    other = np.arange(num_routes)[None, :] != rt[:, None]
    yk, yr = np.nonzero(other)
    ny = yk.shape[0]

    y_cost = cb.insertion_cost[cust[yk], yr]
    savings = cb.savings[cust]
    finite_costs = y_cost[np.isfinite(y_cost)]
    max_cost_scale = max(
        1.0,
        float(finite_costs.max()) if finite_costs.size else 0.0,
        float(np.abs(savings).max()) if m else 0.0,
    )
    e_cost = penalty_multiplier * max_cost_scale

    ncol = m + ny + num_routes
    nrow = m + 3 * num_routes
    x_cols = np.arange(m)
    y_cols = m + np.arange(ny)
    e_cols = m + ny + np.arange(num_routes)

    load = np.array(
        [state.route_load(r) for r in routes], dtype=np.float64
    )  # exact original loads

    rows = np.concatenate(
        [
            x_cols,  # consistency: -x_i
            yk,  # consistency: +y_{i,r}
            m + rt,  # capacity: -d_i x_i
            m + yr,  # capacity: +d_j y_{j,r}
            m + np.arange(num_routes),  # capacity: -e_r
            m + num_routes + rt,  # removal limit
            m + 2 * num_routes + yr,  # insertion limit
        ]
    )
    cols = np.concatenate([x_cols, y_cols, x_cols, y_cols, e_cols, x_cols, y_cols])
    vals = np.concatenate(
        [
            -np.ones(m),
            np.ones(ny),
            -dem,
            dem[yk],
            -np.ones(num_routes),
            np.ones(m),
            np.ones(ny),
        ]
    )

    order = np.argsort(cols, kind="stable")
    rows, cols, vals = rows[order], cols[order], vals[order]
    start = np.zeros(ncol + 1, dtype=np.int32)
    np.cumsum(np.bincount(cols, minlength=ncol), out=start[1:])

    inf = highspy.kHighsInf
    row_lower = np.concatenate(
        [np.zeros(m), np.full(num_routes, -inf), np.full(2 * num_routes, -inf)]
    )
    row_upper = np.concatenate(
        [
            np.zeros(m),
            state.vehicle_capacity - load,
            np.full(2 * num_routes, float(a_param)),
        ]
    )

    lp = highspy.HighsLp()
    lp.num_col_ = ncol
    lp.num_row_ = nrow
    lp.col_cost_ = np.concatenate([-savings, y_cost, np.full(num_routes, e_cost)])
    lp.col_lower_ = np.zeros(ncol)
    lp.col_upper_ = np.concatenate([np.ones(m + ny), np.full(num_routes, inf)])
    lp.row_lower_ = row_lower
    lp.row_upper_ = row_upper
    lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
    lp.a_matrix_.start_ = start
    lp.a_matrix_.index_ = rows.astype(np.int32)
    lp.a_matrix_.value_ = vals
    lp.integrality_ = [highspy.HighsVarType.kInteger] * (m + ny) + [
        highspy.HighsVarType.kContinuous
    ] * num_routes

    kof = np.full(state.n + 1, -1, dtype=np.int64)
    kof[cust] = np.arange(m)
    ycol = np.full((m, num_routes), -1, dtype=np.int64)
    ycol[yk, yr] = y_cols
    return _Model(lp, m, ny, num_routes, yk, yr, cust, kof, ycol)


def _greedy_warm_start(
    state: SolverState, cb: CostBenefit, model: _Model, a_param: int
) -> Optional[np.ndarray]:
    """Cheap greedy primal solution to hand HiGHS as an incumbent.

    Profiling showed B&B needs ~1 node here and nearly all solve time goes
    into *finding* a first e=0 incumbent; a warm start removes that cost
    without changing the model or its optimum. For each overloaded route
    (worst first) repeatedly move the (customer, target route) pair with the
    lowest net cost per unit of overload relieved, honouring capacity and the
    a_param removal/insertion limits. Returns None if it cannot fully repair
    (the solver then simply starts cold).
    """
    routes = state.routes
    num_routes = len(routes)
    cap = state.vehicle_capacity
    loads = np.array([state.route_load(r) for r in routes], dtype=np.float64)
    removed = np.zeros(num_routes, dtype=np.int64)
    inserted = np.zeros(num_routes, dtype=np.int64)
    moved: list[tuple[int, int]] = []
    moved_set: set[int] = set()

    for r in np.argsort(-(loads - cap), kind="stable"):
        r = int(r)
        while loads[r] > cap + _TOL and removed[r] < a_param:
            need = loads[r] - cap
            best: Optional[tuple[float, int, int]] = None
            for i in routes[r][1:-1]:
                d_i = state.demands[i]
                if i in moved_set or d_i <= 0.0:
                    continue
                for t in range(num_routes):
                    if t == r or inserted[t] >= a_param or loads[t] + d_i > cap + _TOL:
                        continue
                    key = (cb.insertion_cost[i, t] - cb.savings[i]) / min(d_i, need)
                    if best is None or key < best[0]:
                        best = (key, int(i), t)
            if best is None:
                return None
            _, i, t = best
            loads[r] -= state.demands[i]
            loads[t] += state.demands[i]
            removed[r] += 1
            inserted[t] += 1
            moved.append((i, t))
            moved_set.add(i)
        if loads[r] > cap + _TOL:
            return None

    col = np.zeros(model.lp.num_col_, dtype=np.float64)
    for i, t in moved:
        k = model.kof[i]
        col[k] = 1.0
        col[model.ycol[k, t]] = 1.0
    return col


# --------------------------------------------------------------------------
# Step 4: deterministic state update
# --------------------------------------------------------------------------


def _apply_moves(state: SolverState, moves: list[Move]) -> list[list[int]]:
    """Return the new routes: moved customers extracted from their original
    routes and inserted at their pre-computed positions. Pure function of
    (routes, moves); route order and tie-breaks are deterministic."""
    routes = state.routes
    dist = state.distance_matrix
    removed: set[int] = {mv.customer for mv in moves}

    inserts: dict[tuple[int, int], list[int]] = {}
    for mv in sorted(moves, key=lambda mv: (mv.to_route, mv.insert_after_index, mv.customer)):
        inserts.setdefault((mv.to_route, mv.insert_after_index), []).append(mv.customer)

    new_routes: list[list[int]] = []
    for r, old in enumerate(routes):
        new: list[int] = []
        for k, node in enumerate(old):
            if node == DEPOT or node not in removed:
                new.append(node)
            group = inserts.get((r, k))
            if group:
                if len(group) == 2:
                    # Two customers share one insertion slot: pick the
                    # cheaper directed order between the surrounding nodes.
                    nxt = next((v for v in old[k + 1 :] if v == DEPOT or v not in removed), DEPOT)
                    prev = new[-1]
                    i, j = group
                    forward = dist[prev, i] + dist[i, j] + dist[j, nxt]
                    backward = dist[prev, j] + dist[j, i] + dist[i, nxt]
                    group = [i, j] if forward <= backward else [j, i]
                new.extend(group)
        if len(new) > 2:  # drop routes emptied by the surgery
            new_routes.append(new)
    return new_routes


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def mip_repair(state: SolverState, config: Optional[MipRepairConfig] = None) -> MipRepairResult:
    """One round of micro-surgery MIP repair; mutates `state` in place.

    Always judges capacity against the real `vehicle_capacity` (the Phase 1
    gamma relaxation is cleared first). If the state is already capacity
    feasible, returns immediately without touching it. If the update would
    not reduce the excess, it is rolled back.
    """
    config = config or MipRepairConfig()
    t_start = time.perf_counter()

    state.capacity_relaxation_gamma = 1.0
    state.evaluate()
    excess_before = state.true_capacity_excess()
    if excess_before <= _TOL:
        return MipRepairResult(
            status="already_feasible",
            excess_before=excess_before,
            excess_after=excess_before,
            capacity_feasible=True,
            total_seconds=time.perf_counter() - t_start,
        )
    if len(state.routes) < 2:
        return MipRepairResult(
            status="no_target_routes",
            excess_before=excess_before,
            excess_after=excess_before,
            total_seconds=time.perf_counter() - t_start,
        )

    cb = precompute_cost_benefit(state)
    model = _build_model(state, cb, config.a_param, config.penalty_multiplier)

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("threads", config.threads)
    h.setOptionValue("random_seed", config.random_seed)
    h.setOptionValue("time_limit", float(config.time_limit_seconds))
    h.setOptionValue("mip_rel_gap", config.mip_rel_gap)
    h.passModel(model.lp)

    warm_started = False
    if config.warm_start:
        warm = _greedy_warm_start(state, cb, model, config.a_param)
        if warm is not None:
            hs = highspy.HighsSolution()
            hs.col_value = warm.tolist()
            warm_started = h.setSolution(hs) == highspy.HighsStatus.kOk

    t_solve = time.perf_counter()
    h.run()
    solve_seconds = time.perf_counter() - t_solve

    info = h.getInfo()
    model_status = h.modelStatusToString(h.getModelStatus())
    has_solution = int(info.primal_solution_status) == int(highspy.kSolutionStatusFeasible)

    result = MipRepairResult(
        status="optimal" if model_status == "Optimal" else "time_limit",
        excess_before=excess_before,
        excess_after=excess_before,
        num_cols=model.lp.num_col_,
        num_rows=model.lp.num_row_,
        solve_seconds=solve_seconds,
        warm_started=warm_started,
    )
    if not has_solution:
        result.status = "no_solution"
        result.total_seconds = time.perf_counter() - t_start
        return result

    result.objective = float(info.objective_function_value)
    sol = np.asarray(h.getSolution().col_value)
    m, ny = model.num_x, model.num_y

    # Parse the binaries: x_i (removed) and y_{i,r} (inserted into r).
    y_selected = np.nonzero(sol[m : m + ny] > 0.5)[0]
    moves = [
        Move(
            customer=int(model.cust[model.y_customer_idx[j]]),
            from_route=int(cb.route_of[model.cust[model.y_customer_idx[j]]]),
            to_route=int(model.y_route[j]),
            insert_after_index=int(
                cb.insertion_pos[model.cust[model.y_customer_idx[j]], model.y_route[j]]
            ),
        )
        for j in y_selected
    ]

    if not moves:  # solver chose to leave the routes untouched
        result.total_seconds = time.perf_counter() - t_start
        return result

    # Apply; keep a snapshot so a non-improving update can be undone.
    old_routes = state.routes
    state.routes = _apply_moves(state, moves)
    state.evaluate()
    excess_after = state.true_capacity_excess()

    if excess_after > excess_before + _TOL:
        state.routes = old_routes
        state.evaluate()
        result.status = "rolled_back"
        result.excess_after = excess_before
    else:
        result.applied = True
        result.moves = moves
        result.excess_after = excess_after

    result.capacity_feasible = result.excess_after <= _TOL
    result.total_seconds = time.perf_counter() - t_start
    return result


def restore_capacity_feasibility(
    state: SolverState,
    config: Optional[MipRepairConfig] = None,
    time_budget_seconds: Optional[float] = None,
) -> MipRepairResult:
    """Repeat micro-surgery rounds until capacity feasible, no progress, or
    out of rounds / time. Each round is still a strictly local (a_param
    <= 2) edit, so the core route structure is preserved overall.

    If a round with a_param=1 makes no progress and `escalate_a_param` is
    set, subsequent rounds use a_param=2.
    """
    config = config or MipRepairConfig()
    deadline = None if time_budget_seconds is None else time.perf_counter() + time_budget_seconds
    t_start = time.perf_counter()

    a_param = config.a_param
    first: Optional[MipRepairResult] = None
    last: Optional[MipRepairResult] = None
    all_moves: list[Move] = []
    total_solve = 0.0
    rounds = 0

    for _ in range(config.max_rounds):
        round_cfg = MipRepairConfig(**{**config.__dict__, "a_param": a_param})
        if deadline is not None:
            remaining = deadline - time.perf_counter()
            if remaining <= 0.0:
                break
            round_cfg.time_limit_seconds = min(round_cfg.time_limit_seconds, remaining)

        res = mip_repair(state, round_cfg)
        rounds += 1
        first = first or res
        last = res
        total_solve += res.solve_seconds
        all_moves.extend(res.moves)

        if res.capacity_feasible or res.status in ("already_feasible", "no_target_routes"):
            break
        progressed = res.applied and res.excess_after < res.excess_before - _TOL
        if not progressed:
            if config.escalate_a_param and a_param == 1:
                a_param = 2
                continue
            break

    if last is None:  # deadline expired before any round ran
        state.evaluate()
        excess = state.true_capacity_excess()
        return MipRepairResult(
            status="time_limit",
            excess_before=excess,
            excess_after=excess,
            capacity_feasible=excess <= _TOL,
            rounds=0,
            total_seconds=time.perf_counter() - t_start,
        )

    last.excess_before = first.excess_before
    last.moves = all_moves
    last.applied = bool(all_moves)
    last.rounds = rounds
    last.total_seconds = time.perf_counter() - t_start
    last.solve_seconds = total_solve
    return last


def warmup() -> None:
    """Trigger numba compilation and HiGHS initialisation on a tiny
    instance. Call once at service start-up so the first real request does
    not pay the JIT cost."""
    d = np.array([[0, 1, 2, 3], [1, 0, 1, 2], [2, 1, 0, 1], [3, 2, 1, 0]], dtype=np.float64)
    s = SolverState(
        d,
        d,
        np.array([0.0, 6.0, 6.0, 1.0]),
        np.zeros(4),
        vehicle_capacity=10.0,
        max_shift_duration=1e9,
        routes=[[0, 1, 2, 0], [0, 3, 0]],
    )
    mip_repair(s, MipRepairConfig(time_limit_seconds=0.5))
