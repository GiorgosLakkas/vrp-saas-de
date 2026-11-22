"""Sprint 10C: shared CVRP normalization, validation and comparison contracts."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from benchmarks.baselines import ReferenceResult, normalized_cvrp, validate_result
from benchmarks.compare import Observation, evaluate, report
from benchmarks.fixtures import make_case


def test_comparison_rounds_one_matrix_identically():
    c = make_case(12, 0, "capacity")
    d, demands, caps = normalized_cvrp(c)
    assert d.dtype == np.int64 and demands.dtype == np.int64
    assert d.shape == (13, 13)
    assert d[1, 2] != d[2, 1]
    assert d[1, 2] == round(float(c.distance_matrix[1, 2]))
    assert all(isinstance(x, int) for x in caps)
    with pytest.raises(ValueError, match="Only capacity-only"):
        normalized_cvrp(make_case(12, 0, "time_windows"))


def test_validation_rejects_unserved_orders_and_capacity_errors():
    c = make_case(8, 0, "capacity")
    a = ReferenceResult("solution", [(0, [0, 1, 0])], .01, .02)
    with pytest.raises(ValueError, match="Missing or duplicate"):
        validate_result(c, a)
    b = ReferenceResult("solution", [(0, [0, 1, 1, 0])], .01, .02)
    with pytest.raises(ValueError, match="Missing or duplicate"):
        validate_result(c, b)
    with pytest.raises(ValueError, match="Invalid reference status"):
        validate_result(c, ReferenceResult("no_solution", [(0, [0, 1, 0])], 0, 0))


def test_valid_canonical_tour_uses_exact_asymmetric_matrix():
    c = make_case(2, 1, "capacity")
    d, _, _ = normalized_cvrp(c)
    result = ReferenceResult("solution", [(0, [0, 2, 1, 0])], .01, .02)
    ok, km = validate_result(c, result)
    assert ok
    assert km == pytest.approx(
        (int(d[0, 2]) + int(d[2, 1]) + int(d[1, 0])) / 1000.
    )


def _obs(solver, status, dist, seed=0):
    return Observation(solver, 12, seed, status, dist, .1, .3, .6, 150.,
                       budget_compliant=status == "ok")


def test_best_observed_not_optimality_gap_and_missing_results_counted():
    rows = [
        _obs("routepilot", "ok", 60.),
        _obs("ortools", "ok", 50.),
        _obs("pyvrp", "no_solution", None),
        _obs("routepilot", "error", None, 1),
        _obs("ortools", "ok", 70., 1),
        _obs("pyvrp", "timeout", None, 1),
    ]
    detail, summary = evaluate(rows)
    routepilot = next(x for x in detail if
                      x["solver"] == "routepilot" and x["seed"] == 0)
    assert routepilot["difference_to_best_observed_pct"] == pytest.approx(20.)
    only_ortools = next(x for x in detail if
                        x["solver"] == "ortools" and x["seed"] == 1)
    assert only_ortools["difference_to_best_observed_pct"] is None
    rp_group = next(x for x in summary if x["solver"] == "routepilot")
    assert rp_group["attempts"] == 2
    assert rp_group["errors"] == 1
    assert rp_group["comparable_case_count"] == 1
    payload = report(rows, .3, 20.)
    assert "best_observed_among_budget_compliant" in payload["metadata"]["comparison"]
    assert "optimality_gap" not in str(payload)
    assert payload["metadata"]["versions"]["numpy"]


def test_optional_reference_solvers_not_required_in_core_tests():
    # These imports MUST NOT require installing OR-Tools or PyVRP.
    import benchmarks.compare as compare
    import benchmarks.baselines as baselines
    assert "ortools" in baselines.SOLVERS
    assert "pyvrp" in compare.SOLVERS


@pytest.mark.parametrize("name", ["routepilot", "ortools", "pyvrp"])
def test_small_real_optional_solver_if_installed(name):
    if name == "ortools":
        pytest.importorskip("ortools")
    if name == "pyvrp":
        pytest.importorskip("pyvrp")
    from benchmarks.baselines import SOLVERS
    case = make_case(5, 7, "capacity")
    result = SOLVERS[name](case, .2)
    valid, distance = validate_result(case, result)
    assert result.status in ("solution", "no_solution")
    if valid:
        assert distance is not None and distance > 0.



def test_over_budget_result_does_not_set_best_observed_cost():
    rows = [
        _obs("routepilot", "ok", 30.),
        _obs("ortools", "ok", 60.),
        _obs("pyvrp", "ok", 55.),
    ]
    rows[0].budget_compliant = False
    detail, summary = evaluate(rows)
    result = next(x for x in detail if x["solver"] == "routepilot")
    assert result["distance_km"] == 30.
    assert result["best_observed_distance_km"] == 55.
    assert result["difference_to_best_observed_pct"] is None
    grouped = next(x for x in summary if x["solver"] == "routepilot")
    assert grouped["budget_overruns"] == 1
    assert grouped["feasible_budget_compliant"] == 0
