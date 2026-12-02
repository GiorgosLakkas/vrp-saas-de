"""Local, read-only evidence checklist for a supervised private pilot.

Reports evidence consistency, not authenticity or permission to launch.
Never contacts a service, creates credentials or modifies the deployment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
from datetime import datetime, timezone

from scripts.release_evidence import REQUIRED
from scripts.pilot_preflight import validate_origin

HARDWARE_STAGES = {"prepare", "stack", "matrices", "demo", "load", "cleanup"}
PREFLIGHT_CHECKS = {
    "liveness", "database_solver_worker_routing_readiness",
    "road_backend_connected_and_url_hidden", "login_and_security_headers",
    "unauthenticated_dashboard_redirect", "unauthenticated_runs_denied",
    "not_public:/docs", "not_public:/redoc", "not_public:/openapi.json",
    "not_public:/ops/metrics",
}
REVIEW_GATES = (
    "dependency_license_security_review",
    "regional_snap_and_customer_coverage",
    "target_capacity_and_soak",
    "target_revision_network_tls_and_provider_review",
    "backup_restore_and_recovery",
    "authenticated_dispatch_and_physical_driver",
    "privacy_legal_and_customer_agreement",
    "support_monitoring_manual_dispatch_contingency",
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _positive_int(value):
    return type(value) is int and value > 0


def _rows_by_key(rows, key, required):
    if not isinstance(rows, list) or len(rows) != len(required):
        return None
    if not all(isinstance(row, dict) and isinstance(row.get(key), str) for row in rows):
        return None
    result = {row[key]: row for row in rows}
    return result if set(result) == set(required) else None


def ci_valid(data, revision, repository):
    if not (data.get("format_version") == 1 and data.get("commit") == revision
            and data.get("repository") == repository
            and data.get("automated_gate") == "passed"
            and data.get("launch_approved") is False):
        return False
    rows = _rows_by_key(data.get("workflows"), "workflow", REQUIRED)
    if rows is None:
        return False
    for name, row in rows.items():
        jobs = row.get("jobs")
        if not (_positive_int(row.get("run_id")) and _positive_int(row.get("run_attempt"))
                and isinstance(jobs, list) and all(isinstance(job, str) for job in jobs)
                and sorted(jobs) == sorted(REQUIRED[name])):
            return False
    return True


def hardware_valid(data, revision):
    host, assessment = data.get("host"), data.get("assessment")
    rows = _rows_by_key(data.get("stages"), "stage", HARDWARE_STAGES)
    digests = data.get("osrm_image_digests")
    return (data.get("schema_version") == 1 and data.get("region") == "oberbayern"
            and isinstance(host, dict) and host.get("revision") == revision
            and isinstance(assessment, dict) and assessment.get("passed") is True
            and assessment.get("issues") == []
            and rows is not None
            and all(type(row.get("exit_code")) is int and row["exit_code"] == 0
                    for row in rows.values())
            and _digest(data.get("pbf_sha256"))
            and _positive_int(data.get("pbf_bytes"))
            and _positive_int(data.get("graph_bytes"))
            and isinstance(digests, list) and any(isinstance(d, str) and
                re.fullmatch(r"ghcr\.io/project-osrm/osrm-backend@sha256:[a-f0-9]{64}", d)
                for d in digests))


def preflight_valid(data, origin):
    rows = _rows_by_key(data.get("checks"), "check", PREFLIGHT_CHECKS)
    return (data.get("format_version") == 1 and data.get("origin") == origin
            and data.get("screening") == "passed" and data.get("launch_approved") is False
            and rows is not None and all(row.get("passed") is True and row.get("error") is None
                                         for row in rows.values()))


def read_record(path, validator):
    if path is None:
        return {"status": "missing", "sha256": None}
    try:
        # Refuse arbitrarily large records; input files are private reports.
        with Path(path).open("rb") as stream:
            raw = stream.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            return {"status": "invalid", "sha256": None}
        data = json.loads(raw)
    except FileNotFoundError:
        return {"status": "missing", "sha256": None}
    except (OSError, ValueError, RecursionError):
        return {"status": "invalid", "sha256": None}
    return {"status": "consistent" if isinstance(data, dict) and validator(data)
            else "invalid_or_failed", "sha256": sha256(raw)}


def review_template(revision, origin, hashes):
    return {"format_version": 1, "revision": revision, "origin": origin,
            "evidence_sha256": hashes,
            "gates": {key: {"status": "pending", "reference": ""} for key in REVIEW_GATES}}


def review_valid(data, revision, origin, hashes):
    gates = data.get("gates")
    if not (data.get("format_version") == 1 and data.get("revision") == revision
            and data.get("origin") == origin and data.get("evidence_sha256") == hashes
            and all(_digest(value) for value in hashes.values())
            and isinstance(gates, dict) and set(gates) == set(REVIEW_GATES)):
        return False
    return all(isinstance(row, dict) and row.get("status") == "reviewed"
               and isinstance(row.get("reference"), str)
               and 1 <= len(row["reference"].strip()) <= 200 for row in gates.values())


def assess(revision, origin, repository, *, ci=None, hardware=None, preflight=None, review=None):
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Provide the full intended release commit SHA")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Provide the GitHub owner/repository")
    origin = validate_origin(origin)
    records = {
        "ci": read_record(ci, lambda d: ci_valid(d, revision, repository)),
        "regional_hardware": read_record(hardware, lambda d: hardware_valid(d, revision)),
        "external_https": read_record(preflight, lambda d: preflight_valid(d, origin)),
    }
    hashes = {key: value["sha256"] for key, value in records.items()}
    review_record = read_record(review, lambda d: review_valid(d, revision, origin, hashes))
    consistent = all(row["status"] == "consistent" for row in records.values())
    documented = review_record["status"] == "consistent"
    return {"format_version": 1, "generated_at": datetime.now(timezone.utc).isoformat(),
            "revision": revision, "repository": repository, "origin": origin,
            "evidence": records, "operator_review": review_record,
            "required_reviews": list(REVIEW_GATES),
            "assessment": "ready_for_owner_decision" if consistent and documented else "blocked",
            "launch_approved": False,
            "limitations": "Local record consistency only; authenticity, freshness, target "
                           "identity and independent review remain operator responsibilities."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--repository", default="GiorgosLakkas/vrp-saas-de")
    for option in ("ci", "hardware", "preflight", "review"):
        parser.add_argument("--" + option, type=Path)
    parser.add_argument("--write-review-template", type=Path)
    args = parser.parse_args()
    try:
        report = assess(args.revision, args.origin, args.repository,
                        ci=args.ci, hardware=args.hardware, preflight=args.preflight,
                        review=args.review)
        if args.write_review_template is not None:
            hashes = {key: value["sha256"] for key, value in report["evidence"].items()}
            template = review_template(args.revision, report["origin"], hashes)
            with args.write_review_template.open("x", encoding="utf-8") as stream:
                json.dump(template, stream, indent=2)
                stream.write("\n")
    except (ValueError, OSError) as exc:
        parser.exit(2, "Readiness input or template write failed: " + type(exc).__name__ + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["assessment"] == "ready_for_owner_decision" else 1


if __name__ == "__main__":
    raise SystemExit(main())
