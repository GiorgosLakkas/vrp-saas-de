"""Sprint 10B isolated scale runner contract tests.

Unit tests mock subprocess boundaries. The GitHub benchmark smoke separately
runs real child workers to catch import/JIT/process differences.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks import scale
from benchmarks.run import CaseMetrics


def _metrics(size=25, seed=2, *, profile="capacity", feasible=True):
    return CaseMetrics(
        profile=profile, customers=size, seed=seed,
        vehicles_available=3, vehicles_used=2,
        assigned_customers=size, unassigned_customers=0,
        full_assignment=True, assigned_routes_feasible=feasible,
        overall_feasible=feasible, distance_km=55.5,
        initial_distance_km=60.0, initial_feasible=True,
        comparable_improvement_pct=7.5 if feasible else None,
        capacity_excess=0.0 if feasible else 2.0,
        lateness_seconds=0., shift_excess_seconds=0.,
        wall_seconds=0.24, cpu_seconds=0.20, iterations=9,
        stopped_by="max_iterations", process_peak_rss_mib_so_far=180.0,
    )


def test_success_isolated_result_and_thread_environment(monkeypatch):
    seen = {}
    metric = _metrics()
    def fake_run(argv, *, env, text, capture_output, timeout, check):
        assert argv[:3] == [scale.sys.executable, "-m", "benchmarks.worker"]
        assert "--result-file" in argv
        assert env["NUMBA_NUM_THREADS"] == "1"
        assert env["OPENBLAS_NUM_THREADS"] == "1"
        assert env["OMP_NUM_THREADS"] == "1"
        assert env["MKL_NUM_THREADS"] == "1"
        assert timeout == 30.0
        file = Path(argv[argv.index("--result-file") + 1])
        file.write_text(json.dumps({
            "schema_version": 1,
            "case": {"profile": "capacity", "customers": 25, "seed": 2},
            "metrics": asdict(metric),
            "warmup_wall_seconds": 1.3,
            "worker_total_wall_seconds": 1.9,
            "worker_peak_rss_mib_including_warmup": 210.0,
        }))
        seen["called"] = True
        return SimpleNamespace(returncode=0, stderr="")
    monkeypatch.setattr(scale.subprocess, "run", fake_run)
    row = scale.run_isolated_case("capacity", 25, 2,
                                  budget_seconds=1., max_iterations=9,
                                  case_timeout_seconds=30.)
    assert seen["called"]
    assert row.status == "ok"
    assert row.metrics["overall_feasible"] is True
    assert row.worker_peak_rss_mib_including_warmup == 210.
    assert row.warmup_wall_seconds == 1.3


def test_worker_timeout_is_retained_not_filtered(monkeypatch):
    def timed_out(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["worker"], timeout=5.)
    monkeypatch.setattr(scale.subprocess, "run", timed_out)
    row = scale.run_isolated_case("capacity", 25, 1,
                                  budget_seconds=.2, max_iterations=10,
                                  case_timeout_seconds=5.)
    assert row.status == "timeout"
    assert row.metrics is None
    summary = scale.summarize([row])
    assert summary[0]["attempted"] == 1
    assert summary[0]["completed"] == 0
    assert summary[0]["timeouts"] == 1
    assert summary[0]["median_distance_km_full_feasible_only"] is None


def test_failed_worker_is_recorded(monkeypatch):
    monkeypatch.setattr(
        scale.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=2, stderr="fatal error"),
    )
    row = scale.run_isolated_case("overflow", 50, 0,
                                  budget_seconds=.2, max_iterations=10,
                                  case_timeout_seconds=5.)
    assert row.status == "error"
    assert "fatal error" in row.error


def test_mismatched_worker_payload_is_rejected(monkeypatch):
    def fake_run(argv, **kwargs):
        target = Path(argv[argv.index("--result-file") + 1])
        target.write_text(json.dumps({
            "schema_version": 1,
            "case": {"profile": "capacity", "customers": 50, "seed": 2},
            "metrics": asdict(_metrics()),
            "warmup_wall_seconds": 1.,
            "worker_peak_rss_mib_including_warmup": 200.,
        }))
        return SimpleNamespace(returncode=0, stderr="")
    monkeypatch.setattr(scale.subprocess, "run", fake_run)
    row = scale.run_isolated_case("capacity", 25, 2,
                                  budget_seconds=1., max_iterations=10,
                                  case_timeout_seconds=30.)
    assert row.status == "error"
    assert "identifier" in row.error


def test_summary_feasibility_and_report_artifacts(tmp_path):
    good = scale.ScaleOutcome(
        "capacity", 25, 2, "ok", 2.0, 1.0, 210., None,
        asdict(_metrics())
    )
    bad = scale.ScaleOutcome(
        "capacity", 25, 3, "ok", 2.0, 1.0, 220., None,
        asdict(_metrics(seed=3, feasible=False))
    )
    timeout = scale.ScaleOutcome("capacity", 25, 4, "timeout", 5., error="deadline")
    summary = scale.summarize([good, bad, timeout])
    assert summary[0]["attempted"] == 3
    assert summary[0]["completed"] == 2
    assert summary[0]["full_feasible"] == 1
    assert summary[0]["median_distance_km_full_feasible_only"] == 55.5
    assert summary[0]["p90_solve_wall_seconds_completed_only"] == pytest.approx(.24)
    assert summary[0]["median_worker_peak_rss_mib_completed_only"] == 215.
    report = scale.make_report(
        [good, bad, timeout], sizes=[25], seeds=[2, 3, 4],
        profiles=["capacity"], budget_seconds=1.,
        max_iterations=10, case_timeout_seconds=5.,
    )
    json_path = tmp_path / "nested" / "scale.json"
    csv_path = tmp_path / "nested" / "scale.csv"
    scale.save_report(report, json_path, csv_path)
    decoded = json.loads(json_path.read_text())
    assert decoded["summary"][0]["timeouts"] == 1
    assert decoded["metadata"]["memory_measure"].startswith("Max RSS")
    assert "optimality_gap" not in str(decoded)
    assert len(csv_path.read_text().splitlines()) == 4


@pytest.mark.parametrize("profile,size,seed", [
    ("unknown", 25, 0), ("capacity", 1, 0),
    ("capacity", 1001, 0), ("capacity", 25, -1),
])
def test_invalid_case_fails_validation(profile, size, seed):
    with pytest.raises(ValueError):
        scale.run_isolated_case(
            profile, size, seed, budget_seconds=1.,
            max_iterations=10, case_timeout_seconds=10.,
        )


def test_cli_requires_timeout_larger_than_solve_budget():
    with pytest.raises(SystemExit, match="Timeout must exceed"):
        scale.main([
            "--sizes", "25", "--seeds", "0", "--profiles", "capacity",
            "--budget-seconds", "10", "--case-timeout-seconds", "9",
        ])
