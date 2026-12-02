"""Offline checks for the external pilot screening contract."""
import httpx
import pytest

from scripts.pilot_preflight import collect, validate_origin


ORIGIN = "https://pilot.example.com"
HEADERS = {
    "cache-control": "no-store",
    "strict-transport-security": "max-age=31536000",
    "content-security-policy": "default-src 'self'; script-src 'self' 'sha256-example'",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
}


def good(request):
    path = request.url.path
    if path == "/live":
        return httpx.Response(200, json={"status": "alive"}, headers=HEADERS)
    if path == "/ready":
        return httpx.Response(200, json={"status": "ready", "checks": {
            "solver": True, "database": True, "job_supervisor": True,
            "routing": True}}, headers=HEADERS)
    if path == "/health":
        return httpx.Response(200, json={"status": "ok", "osrm_connected": True,
                                        "osrm_url": ""}, headers=HEADERS)
    if path == "/login":
        return httpx.Response(200, text="login", headers=HEADERS)
    if path == "/":
        return httpx.Response(303, headers={"location": "/login"})
    if path == "/api/v1/runs":
        return httpx.Response(401)
    return httpx.Response(404)


def test_success_does_not_authorize_launch():
    seen = []

    def handler(request):
        seen.append(request)
        return good(request)

    report = collect(ORIGIN, transport=httpx.MockTransport(handler))
    assert report["screening"] == "passed"
    assert report["launch_approved"] is False
    assert len(report["checks"]) == len(seen) == 10
    assert all(r.method == "GET" and "authorization" not in r.headers for r in seen)


@pytest.mark.parametrize("value", [
    "http://pilot.example.com", "https://localhost", "https://127.0.0.1",
    "https://[::1]", "https://routepilot.test", "https://user:pw@pilot.example.com",
    "https://pilot.example.com/path", "https://pilot.example.com?key=x",
    "https://pilot.example.com/#x", "https://pilot.example.com:99999",
    "https://pilot.example.com\n", "https://pilot.example.com?",
])
def test_bad_origin(value):
    with pytest.raises(ValueError):
        validate_origin(value)


def test_normalized_origin():
    assert validate_origin("https://Pilot.Example.com:443/") == ORIGIN


@pytest.mark.parametrize(("path", "replacement", "failed"), [
    ("/ready", lambda: httpx.Response(200, json={"status": "ready"}, headers=HEADERS),
     "database_solver_worker_routing_readiness"),
    ("/ready", lambda: httpx.Response(200, json={"status": "ready", "checks": {
        "solver": True, "database": True, "job_supervisor": True,
        "routing": False}}, headers=HEADERS), "database_solver_worker_routing_readiness"),
    ("/health", lambda: httpx.Response(200, json={"status": "ok", "osrm_connected": True,
        "osrm_url": "private-backend-secret"}, headers=HEADERS), "road_backend_connected_and_url_hidden"),
    ("/login", lambda: httpx.Response(200, headers={**HEADERS,
        "content-security-policy": "script-src 'self' 'unsafe-inline'"}), "login_and_security_headers"),
    ("/", lambda: httpx.Response(303, headers={"location": "https://other.example.com/login"}),
     "unauthenticated_dashboard_redirect"),
    ("/api/v1/runs", lambda: httpx.Response(200, json=[]), "unauthenticated_runs_denied"),
    ("/ops/metrics", lambda: httpx.Response(200), "not_public:/ops/metrics"),
])
def test_failed_screening(path, replacement, failed):
    def handler(request):
        return replacement() if request.url.path == path else good(request)

    report = collect(ORIGIN, transport=httpx.MockTransport(handler))
    assert report["screening"] == "failed"
    assert [c["check"] for c in report["checks"] if not c["passed"]] == [failed]
    assert "private-backend-secret" not in str(report)
    assert report["launch_approved"] is False


def test_transport_failure_is_reported_without_request_details():
    def handler(request):
        raise httpx.ConnectError("private diagnostic", request=request)

    report = collect(ORIGIN, transport=httpx.MockTransport(handler))
    assert report["screening"] == "failed"
    assert all(c["error"] == "ConnectError" for c in report["checks"])
    assert "private diagnostic" not in str(report)
