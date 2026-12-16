"""Sprint 22D: issue #12 root cause guard (no wall-clock thresholds).

The 12-order 0.5 s benchmark overrun was reproduced as Numba compiling
`mip_repair._cost_benefit_kernel` for a NEW type signature inside the timed
solve: benchmark fixtures mark the duration matrix read-only, and a read-only
array is a different Numba type from the writable matrices production passes.
The first HiGHS repair call then spent ~1-1.5 s in precompute_cost_benefit()
on a cold cache (HiGHS itself took < 1 ms). See docs/SPRINT22D.md.

These tests compare the set of compiled Numba signatures before and after a
deterministic, iteration-bounded workload. They never assert elapsed time, so
they do not depend on runner hardware. Each scenario runs in a fresh Python
interpreter: within one pytest process an earlier test may already have
loaded the signature, which would hide a missing warm-up.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
import json, sys
import numpy as np
from numba.core.registry import CPUDispatcher
import app.solver.state as S, app.solver.local_search as L, app.solver.mip_repair as M
from app.solver.engine import EngineConfig, SolverEngine, warmup_solver
from app.solver.mip_repair import restore_capacity_feasibility
from app.solver.state import SolverState

def signatures():
    return {f"{m.__name__.rsplit('.', 1)[-1]}.{name}": {str(s) for s in d.signatures}
            for m in (S, L, M) for name, d in vars(m).items()
            if isinstance(d, CPUDispatcher)}

scenario = sys.argv[1]
if scenario == "benchmark":
    from benchmarks.compare import warm_routepilot_benchmark
    warm_routepilot_benchmark()
else:
    warmup_solver()
before = signatures()

def instances():
    if scenario in ("benchmark", "control"):
        # Exactly the input types benchmarks.baselines.solve_routepilot uses:
        # writable rounded distance, READ-ONLY fixture duration matrix.
        from benchmarks.baselines import normalized_cvrp
        from benchmarks.fixtures import make_case
        case = make_case(12, 0, "capacity")
        dist, demand, caps = normalized_cvrp(case)
        assert not case.duration_matrix.flags.writeable
        yield (dist.astype(np.float64), case.duration_matrix,
               demand.astype(np.float64), np.zeros(case.size + 1),
               [float(c) for c in caps], [1e9] * len(caps), None, False)
        return
    # Production-like: writable matrices, as app/services/osrm.py and the
    # isolated worker (unpickled arrays) provide them.
    rng = np.random.default_rng(22)
    n = 12
    dist = rng.uniform(200.0, 5000.0, (n + 1, n + 1))
    np.fill_diagonal(dist, 0.0)
    dur = dist / 9.0
    demand = np.concatenate([[0.0], rng.integers(2, 10, n).astype(float)])
    service = np.full(n + 1, 120.0)
    service[0] = 0.0
    caps = [30.0, 25.0, 25.0]
    windows = (np.zeros(n + 1), np.full(n + 1, 8 * 3600.0))
    yield dist, dur, demand, service, caps, [1e9] * 3, None, False
    yield dist, dur, demand, service, caps, [9 * 3600.0] * 3, windows, False
    yield dist, dur, demand, service, caps, [10 * 3600.0] * 3, windows, True

repairs = 0
iterations = 0
for dist, dur, demand, service, caps, shifts, windows, breaks in instances():
    earliest, latest = windows if windows is not None else (None, None)
    # Deliberately overloaded fixed-fleet state: forces a real HiGHS repair
    # (precompute_cost_benefit + model + h.run) independent of timing.
    customers = list(range(1, len(demand)))
    state = SolverState(
        dist, dur, demand, service, caps[0], 1e9,
        earliest_arrival=earliest, latest_arrival=latest,
        route_capacities=caps, route_shift_limits=shifts,
        enforce_arbzg_breaks=breaks,
        routes=[[0, *customers, 0]] + [[0, 0] for _ in caps[1:]],
    )
    result = restore_capacity_feasibility(state)
    repairs += int(result.rounds >= 1)
    # Iteration-bounded engine run: covers construction and the scanner.
    engine = SolverEngine(
        dist, dur, demand, service, caps[0], 1e9,
        earliest_arrival=earliest, latest_arrival=latest,
        route_capacities=caps, route_shift_limits=shifts,
        config=EngineConfig(time_budget_seconds=60.0, max_iterations=40,
                            enforce_arbzg_breaks=breaks),
    )
    engine.solve()
    iterations += engine.stats.iterations

after = signatures()
new = {k: sorted(v - before.get(k, set())) for k, v in after.items()}
print(json.dumps({"new": {k: v for k, v in new.items() if v},
                  "repairs": repairs, "iterations": iterations}))
'''


def _probe(scenario: str) -> dict:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run(
        [sys.executable, "-c", PROBE, scenario], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("scenario", ["production", "benchmark"])
def test_warmed_solver_compiles_no_new_signature_during_solve(scenario):
    out = _probe(scenario)
    assert out["repairs"] >= 1, "probe must exercise a real HiGHS repair"
    assert out["iterations"] >= 1, "probe must exercise the Phase 1 scanner"
    assert out["new"] == {}, (
        "Numba compiled/loaded a signature after warm-up; that cost would land "
        f"inside a timed solve (issue #12): {out['new']}"
    )


def test_readonly_matrix_without_benchmark_warmup_reproduces_issue_12_cause():
    """Negative control: proves the probe can see the issue #12 mechanism."""
    out = _probe("control")
    assert out["repairs"] >= 1
    assert "mip_repair._cost_benefit_kernel" in out["new"]
    assert any("True, aligned=True" in sig
               for sig in out["new"]["mip_repair._cost_benefit_kernel"])
