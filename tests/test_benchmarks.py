"""Sprint 10A benchmark contract tests; not unreliable clock speed assertions."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from app.solver.state import SolverState
from benchmarks.fixtures import PROFILES, make_case
from benchmarks.run import make_report, run_case, save_report, summarize, verify_state


@pytest.mark.parametrize("profile", PROFILES)
def test_synthetic_cases_are_reproducible_asymmetric_and_preserve_vehicle_pairs(profile):
    a = make_case(16, 17, profile)
    b = make_case(16, 17, profile)
    assert np.array_equal(a.distance_matrix, b.distance_matrix)
    assert np.array_equal(a.duration_matrix, b.duration_matrix)
    assert np.array_equal(a.demands, b.demands)
    assert np.array_equal(a.service_times, b.service_times)
    assert np.all(np.diag(a.distance_matrix) == 0)
    assert np.all(np.diag(a.duration_matrix) == 0)
    assert not np.allclose(a.distance_matrix, a.distance_matrix.T)
    assert a.distance_matrix.shape == (17, 17)
    assert not a.distance_matrix.flags.writeable
    assert len(a.capacities) == len(a.shift_limits)
    assert list(a.capacities) == sorted(a.capacities, reverse=True)


@pytest.mark.parametrize("invalid_size", [0, 1, -1, 1001])
def test_invalid_scenario_size_is_rejected(invalid_size):
    with pytest.raises(ValueError, match="size"):
        make_case(invalid_size, 0)


@pytest.mark.parametrize("profile", ["capacity", "time_windows", "mixed_shift", "overflow"])
def test_smoke_run_reports_real_partition_and_no_fabricated_optimality(profile):
    case = make_case(8, 13, profile)
    result = run_case(case, budget_seconds=0.1, max_iterations=4)
    assert result.customers == 8
    assert result.assigned_customers + result.unassigned_customers == 8
    assert 0 <= result.vehicles_used <= len(case.capacities)
    assert result.wall_seconds > 0
    assert result.distance_km >= 0
    if profile == "overflow":
        assert result.initial_feasible is None
        assert result.initial_distance_km is None
        assert result.comparable_improvement_pct is None
        assert result.overall_feasible == (
            result.assigned_routes_feasible and result.unassigned_customers == 0
        )
    else:
        assert result.initial_feasible is not None
        assert result.initial_distance_km is not None
        assert result.unassigned_customers == 0


def test_invariant_checker_rejects_duplicate_stops():
    case = make_case(10, 0, "capacity")
    state = SolverState(
        case.distance_matrix, case.duration_matrix, case.demands,
        case.service_times, case.capacities[0], 1.0e9,
        route_capacities=case.capacities, route_shift_limits=case.shift_limits,
        routes=[[0, 1, 0], [0, 1, 0]],
    )
    with pytest.raises(AssertionError, match="Duplicate customer"):
        verify_state(case, state, [])


def test_feasibility_filtered_improvement_and_json_csv_output(tmp_path):
    case = make_case(8, 7, "capacity")
    row = run_case(case, budget_seconds=0.1, max_iterations=4)
    incomparable = replace(
        row, seed=8, initial_feasible=False, overall_feasible=False,
        comparable_improvement_pct=None,
    )
    group = summarize([row, incomparable])
    assert len(group) == 1
    assert group[0]["runs"] == 2
    assert group[0]["comparable_distance_improvement_samples"] == int(
        row.comparable_improvement_pct is not None
    )
    report = make_report(
        [row, incomparable], budget_seconds=0.1,
        max_iterations=4, warmup_seconds=None,
    )
    assert report["metadata"]["matrix_source"] == "synthetic_asymmetric_not_real_roads"
    assert report["schema_version"] == 1
    assert "optimality_gap" not in str(report)
    json_file = tmp_path / "nested" / "report.json"
    csv_file = tmp_path / "nested" / "report.csv"
    save_report(report, json_file, csv_file)
    assert json_file.exists()
    assert csv_file.exists()
    assert len(csv_file.read_text().splitlines()) == 3
