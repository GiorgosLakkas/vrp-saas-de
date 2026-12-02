"""Read-only external HTTPS screening for an operator-controlled pilot origin.

No credentials, customer data, mutations, load tests or deployment approval.
Run from outside the target network with ordinary trusted CA verification.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
from urllib.parse import urlsplit

import httpx

READY_KEYS = ("solver", "database", "job_supervisor", "routing")


def validate_origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        raise ValueError("A valid HTTPS DNS origin is required") from None
    if (parts.scheme != "https" or not host or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/")
            or parts.query or parts.fragment or "?" in value or "#" in value
            or any(ch.isspace() or ord(ch) < 32 for ch in value)
            or not re.fullmatch(r"[a-z0-9.-]+", host)
            or "." not in host or host.endswith((".localhost", ".local", ".test"))
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in host.split("."))):
        raise ValueError("Use an HTTPS DNS origin without a path, credentials or query")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("Use the deployed DNS hostname, not an IP address")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid origin port")
    return "https://" + host + (f":{port}" if port not in (None, 443) else "")


def _json(response):
    try:
        result = response.json()
    except ValueError:
        return {}
    return result if isinstance(result, dict) else {}


def _no_store(response):
    return "no-store" in {part.strip().lower() for part in
                          response.headers.get("cache-control", "").split(",")}


def _login_headers(response):
    headers = response.headers
    hsts = headers.get("strict-transport-security", "")
    match = re.search(r"(?:^|;)\s*max-age\s*=\s*(\d{1,12})(?:\s*;|\s*$)", hsts, re.I)
    directives = [part.strip().split() for part in
                  headers.get("content-security-policy", "").split(";")]
    scripts = [part[1:] for part in directives if part and part[0] == "script-src"]
    return (match is not None and int(match.group(1)) >= 31536000
            and len(scripts) == 1 and "'self'" in scripts[0]
            and any(token.startswith("'sha256-") for token in scripts[0])
            and all(token == "'self'" or token.startswith("'sha256-")
                    for token in scripts[0])
            and headers.get("x-content-type-options", "").lower() == "nosniff"
            and headers.get("x-frame-options", "").upper() == "DENY"
            and headers.get("referrer-policy", "").lower() == "no-referrer"
            and _no_store(response))


def collect(origin: str, *, transport=None):
    """Report boolean screening checks, not response bodies or credentials.

    Transport injection is solely for offline regression tests. The CLI
    always uses normal certificate and hostname verification.
    """
    origin = validate_origin(origin)
    checks = []

    def record(name, path, predicate):
        try:
            # GET only, no credentials or redirects, no environment proxy.
            response = client.get(path)
            passed = bool(predicate(response))
            status = response.status_code
            error = None
        except httpx.HTTPError as exc:
            passed, status, error = False, None, type(exc).__name__
        checks.append({"check": name, "passed": passed, "status": status,
                       "error": error})

    with httpx.Client(base_url=origin, timeout=10.0, verify=True,
                      follow_redirects=False, trust_env=False,
                      transport=transport) as client:
        record("liveness", "/live", lambda r:
               r.status_code == 200 and _json(r).get("status") == "alive"
               and _no_store(r))

        def ready(r):
            payload = _json(r)
            details = payload.get("checks")
            return (r.status_code == 200 and payload.get("status") == "ready"
                    and isinstance(details, dict)
                    and all(details.get(k) is True for k in READY_KEYS)
                    and _no_store(r))

        record("database_solver_worker_routing_readiness", "/ready", ready)
        record("road_backend_connected_and_url_hidden", "/health", lambda r:
               r.status_code == 200 and _json(r).get("status") == "ok"
               and _json(r).get("osrm_connected") is True
               and _json(r).get("osrm_url") == "" and _no_store(r))
        record("login_and_security_headers", "/login", lambda r:
               r.status_code == 200 and _login_headers(r))
        record("unauthenticated_dashboard_redirect", "/", lambda r:
               r.status_code == 303 and r.headers.get("location") == "/login")
        record("unauthenticated_runs_denied", "/api/v1/runs", lambda r:
               r.status_code == 401)
        for path in ("/docs", "/redoc", "/openapi.json", "/ops/metrics"):
            record("not_public:" + path, path, lambda r: r.status_code == 404)

    return {"format_version": 1, "origin": origin,
            "screening": "passed" if all(c["passed"] for c in checks) else "failed",
            "checks": checks, "launch_approved": False,
            "limitations": "Read-only external screening; no authenticated, host, "
                           "capacity, backup, privacy or customer acceptance evidence."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--confirm-authorized-target", action="store_true",
                        help="Confirm you operate or have permission to test this origin")
    args = parser.parse_args()
    if not args.confirm_authorized_target:
        parser.error("Explicit authorized target confirmation required")
    try:
        report = collect(args.origin)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
    return 0 if report["screening"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
