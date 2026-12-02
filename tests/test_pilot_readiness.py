"""Local evidence screening, including stale and incomplete records."""
import json

import pytest

from scripts.pilot_readiness import (
    HARDWARE_STAGES, PREFLIGHT_CHECKS, REVIEW_GATES, assess, review_template,
)
from scripts.release_evidence import REQUIRED

SHA = "a" * 40
REPO = "example/routepilot"
ORIGIN = "https://pilot.example.com"


def write(path, value):
    path.write_text(json.dumps(value))
    return path


@pytest.fixture
def evidence(tmp_path):
    ci = {"format_version": 1, "commit": SHA, "repository": REPO,
          "automated_gate": "passed", "launch_approved": False,
          "workflows": [{"workflow": name, "run_id": i + 1, "run_attempt": 1,
                         "jobs": sorted(jobs)} for i, (name, jobs) in enumerate(REQUIRED.items())]}
    hardware = {"schema_version": 1, "region": "oberbayern", "host": {"revision": SHA},
                "assessment": {"passed": True, "issues": []},
                "stages": [{"stage": name, "exit_code": 0} for name in sorted(HARDWARE_STAGES)],
                "pbf_sha256": "b" * 64, "pbf_bytes": 1, "graph_bytes": 2,
                "osrm_image_digests": ["ghcr.io/project-osrm/osrm-backend@sha256:" + "c" * 64]}
    preflight = {"format_version": 1, "origin": ORIGIN, "screening": "passed",
                 "launch_approved": False, "checks": [
                     {"check": name, "passed": True, "error": None}
                     for name in sorted(PREFLIGHT_CHECKS)]}
    return {name: write(tmp_path / (name + ".json"), obj)
            for name, obj in (("ci", ci), ("hardware", hardware), ("preflight", preflight))}


def run(**kwargs):
    return assess(SHA, ORIGIN, REPO, **kwargs)


def test_missing_records_block():
    report = run()
    assert report["assessment"] == "blocked"
    assert all(row["status"] == "missing" for row in report["evidence"].values())
    assert report["launch_approved"] is False


def test_consistent_automated_records_still_require_operator_review(evidence):
    report = run(**evidence)
    assert report["assessment"] == "blocked"
    assert all(row["status"] == "consistent" for row in report["evidence"].values())


def test_complete_review_never_approves_launch(evidence, tmp_path):
    report = run(**evidence)
    hashes = {key: row["sha256"] for key, row in report["evidence"].items()}
    review = review_template(SHA, ORIGIN, hashes)
    path = write(tmp_path / "review.json", review)
    assert run(**evidence, review=path)["assessment"] == "blocked"
    for gate in REVIEW_GATES:
        review["gates"][gate] = {"status": "reviewed", "reference": "private evidence ID"}
    write(path, review)
    report = run(**evidence, review=path)
    assert report["assessment"] == "ready_for_owner_decision"
    assert report["launch_approved"] is False
    assert "private evidence ID" not in str(report)
    # Even a semantically equivalent report rewrite invalidates reviewed hashes.
    evidence["ci"].write_text(evidence["ci"].read_text() + "\n")
    assert run(**evidence, review=path)["assessment"] == "blocked"


@pytest.mark.parametrize("record,key,value", [
    ("ci", "commit", "d" * 40), ("ci", "workflows", []),
    ("hardware", "host", {"revision": "d" * 40}),
    ("hardware", "assessment", {"passed": False, "issues": ["failed"]}),
    ("hardware", "stages", []), ("hardware", "osrm_image_digests", []),
    ("preflight", "origin", "https://other.example.com"),
    ("preflight", "checks", []),
])
def test_mismatched_and_incomplete_records(evidence, record, key, value):
    path = evidence[record]
    data = json.loads(path.read_text())
    data[key] = value
    write(path, data)
    report = run(**evidence)
    assert report["assessment"] == "blocked"
    assert any(row["status"] == "invalid_or_failed" for row in report["evidence"].values())


def test_duplicate_checks_cannot_replace_required_check(evidence):
    path = evidence["preflight"]
    data = json.loads(path.read_text())
    data["checks"][0] = data["checks"][1]
    write(path, data)
    assert run(**evidence)["evidence"]["external_https"]["status"] == "invalid_or_failed"


def test_invalid_json_and_type(evidence):
    evidence["hardware"].write_text("{")
    assert run(**evidence)["evidence"]["regional_hardware"]["status"] == "invalid"
    write(evidence["hardware"], [])
    assert run(**evidence)["evidence"]["regional_hardware"]["status"] == "invalid_or_failed"
