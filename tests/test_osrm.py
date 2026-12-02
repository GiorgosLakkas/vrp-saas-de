"""
Tests for app/services/osrm.py.

OSRM is simulated in-process with httpx.MockTransport. The stand-in honours the
`sources` / `destinations` query parameters and enforces a table-size limit, so
the chunking logic is genuinely exercised; failures (connect error, HTTP 500,
bad JSON, code != Ok, timeout, null entries) are injected on purpose.
No network access is needed.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import numpy as np
import pytest

from app.services.osrm import (
    ASYMMETRY_AMPLITUDE,
    MAX_ROAD_SNAP_DISTANCE_M,
    fetch_route_geometry_ex,
    ROAD_CIRCUITY_FACTOR,
    URBAN_SPEED_MS,
    OSRMError,
    fallback_matrices,
    fetch_osrm_matrices,
    fetch_osrm_matrices_ex,
    haversine_matrix_m,
)

# (lon, lat) -- approximate Munich locations
MARIENPLATZ = (11.5755, 48.1374)
HAUPTBAHNHOF = (11.5600, 48.1403)
PASING = (11.4600, 48.1500)
GARCHING = (11.6510, 48.2490)


def munich_coords(n: int, seed: int = 0) -> list[tuple[float, float]]:
    rng = np.random.default_rng(seed)
    # 6 decimals (~0.1 m): the precision the client puts in the URL, so the
    # mock OSRM computes from exactly the coordinates the test holds.
    return [(round(11.4 + rng.random() * 0.3, 6), round(48.08 + rng.random() * 0.14, 6)) for _ in range(n)]


def run(coro):
    return asyncio.run(coro)


def mock_osrm(max_size=100, requests=None, null_pairs=(), mutate=None):
    """In-process OSRM `table` service built on the same pairwise formula as the fallback."""

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if mutate is not None:
            forced = mutate(request)
            if forced is not None:
                return forced
        coord_str = request.url.path.split("/table/v1/driving/")[1]
        coords = [tuple(map(float, c.split(","))) for c in coord_str.split(";")]
        if len(coords) > max_size:
            return httpx.Response(400, json={"code": "TooBig", "message": "Too many table coordinates"})
        dur, dist = fallback_matrices(coords)
        params = request.url.params
        src = [int(x) for x in params["sources"].split(";")] if "sources" in params else list(range(len(coords)))
        dst = [int(x) for x in params["destinations"].split(";")] if "destinations" in params else list(range(len(coords)))
        durations = dur[np.ix_(src, dst)].tolist()
        distances = dist[np.ix_(src, dst)].tolist()
        for (i, j) in null_pairs:  # unreachable pair, only for the unchunked case
            durations[i][j] = None
            distances[i][j] = None
        return httpx.Response(200, json={"code": "Ok", "durations": durations, "distances": distances})

    return httpx.MockTransport(handler)


async def _fetch(transport, coords, **kw):
    async with httpx.AsyncClient(transport=transport) as client:
        return await fetch_osrm_matrices_ex(coords, "http://osrm.test", client=client, **kw)


# --------------------------------------------------------------------------
# Deterministic fallback
# --------------------------------------------------------------------------


def test_fallback_shape_dtype_diagonal():
    coords = munich_coords(20)
    duration, distance = fallback_matrices(coords)
    for m in (duration, distance):
        assert m.shape == (20, 20)
        assert m.dtype == np.float64
        assert m.flags["C_CONTIGUOUS"]
        assert np.all(np.diag(m) == 0.0)
        assert np.all(m[~np.eye(20, dtype=bool)] > 0.0)


def test_fallback_is_deterministic():
    coords = munich_coords(15, seed=3)
    d1, m1 = fallback_matrices(coords)
    d2, m2 = fallback_matrices(coords)
    assert np.array_equal(d1, d2) and np.array_equal(m1, m2)


def test_fallback_is_slightly_asymmetric():
    _, distance = fallback_matrices(munich_coords(30, seed=1))
    assert not np.allclose(distance, distance.T)
    off = ~np.eye(30, dtype=bool)
    ratio = distance[off] / distance.T[off]
    # slight: well within the +/-4% amplitude on each leg
    assert np.all(ratio > (1 - ASYMMETRY_AMPLITUDE) / (1 + ASYMMETRY_AMPLITUDE) - 1e-6)
    assert np.all(ratio < (1 + ASYMMETRY_AMPLITUDE) / (1 - ASYMMETRY_AMPLITUDE) + 1e-6)
    assert np.abs(distance - distance.T).max() > 1.0  # but genuinely non-zero (meters)


def test_fallback_formula_circuity_speed_and_munich_sanity():
    coords = [MARIENPLATZ, HAUPTBAHNHOF, PASING, GARCHING]
    duration, distance = fallback_matrices(coords)
    straight = haversine_matrix_m(coords)

    off = ~np.eye(4, dtype=bool)
    factor = distance[off] / (straight[off] * ROAD_CIRCUITY_FACTOR)
    assert np.all(np.abs(factor - 1.0) <= ASYMMETRY_AMPLITUDE + 1e-9)  # circuity x bounded asymmetry
    assert np.allclose(duration, distance / URBAN_SPEED_MS)  # 35 km/h
    assert URBAN_SPEED_MS == pytest.approx(35.0 / 3.6)

    # Marienplatz -> Pasing: ~8.7 km straight => ~11.8 km by road (+/-4%), ~20 min at 35 km/h
    assert 11_000 < distance[0, 2] < 12_700
    assert 1_100 < duration[0, 2] < 1_350
    # Marienplatz <-> Hauptbahnhof: ~1.2 km straight
    assert 1_400 < distance[0, 1] < 1_900


def test_fallback_rejects_bad_coordinates():
    with pytest.raises(ValueError):
        fallback_matrices([])
    with pytest.raises(ValueError):
        fallback_matrices([(11.5, 95.0)])  # lat out of range
    with pytest.raises(ValueError):
        fallback_matrices([(190.0, 48.0)])  # lon out of range
    with pytest.raises(ValueError):
        fallback_matrices([(float("nan"), 48.0)])


# --------------------------------------------------------------------------
# OSRM happy path
# --------------------------------------------------------------------------


def test_offline_mode_uses_fallback_without_network():
    coords = munich_coords(6)
    for url in ("", None):
        res = run(fetch_osrm_matrices_ex(coords, url))
        assert res.source == "fallback"
        assert "offline" in res.note


def test_tuple_api_returns_duration_then_distance():
    coords = [MARIENPLATZ, HAUPTBAHNHOF, PASING]
    duration, distance = run(fetch_osrm_matrices(coords, ""))
    assert duration.shape == distance.shape == (3, 3)
    assert np.allclose(duration, distance / URBAN_SPEED_MS)  # order is (duration, distance)
    assert duration[0, 2] < distance[0, 2]  # seconds < meters for a 20-minute trip


def test_osrm_request_format_and_parsing():
    seen: list[httpx.Request] = []
    coords = [MARIENPLATZ, HAUPTBAHNHOF, PASING]
    res = run(_fetch(mock_osrm(requests=seen), coords))

    assert res.source == "osrm" and res.note is None
    assert len(seen) == 1
    req = seen[0]
    assert req.url.path == "/table/v1/driving/11.575500,48.137400;11.560000,48.140300;11.460000,48.150000"
    assert req.url.params["annotations"] == "duration,distance"
    assert req.url.params["radiuses"] == ";".join([str(MAX_ROAD_SNAP_DISTANCE_M)] * len(coords))
    exp_dur, exp_dist = fallback_matrices(coords)
    assert np.allclose(res.duration_matrix, exp_dur) and np.allclose(res.distance_matrix, exp_dist)
    assert res.duration_matrix.dtype == res.distance_matrix.dtype == np.float64


def test_oversized_request_is_chunked_and_reassembled_exactly():
    coords = munich_coords(25, seed=2)
    seen: list[httpx.Request] = []
    res = run(_fetch(mock_osrm(max_size=10, requests=seen), coords, max_table_size=10))

    assert res.source == "osrm"
    assert len(seen) == 25  # ceil(25/5)^2 blocks of 5 sources x 5 destinations
    for req in seen:
        n_coords = len(req.url.path.split("/table/v1/driving/")[1].split(";"))
        assert n_coords <= 10
        assert req.url.params["radiuses"].split(";") == [str(MAX_ROAD_SNAP_DISTANCE_M)] * n_coords
    exp_dur, exp_dist = fallback_matrices(coords)
    assert np.allclose(res.duration_matrix, exp_dur) and np.allclose(res.distance_matrix, exp_dist)
    assert np.all(np.diag(res.duration_matrix) == 0.0)


def test_unreachable_pairs_are_patched_and_noted():
    coords = munich_coords(5, seed=4)
    res = run(_fetch(mock_osrm(null_pairs=[(0, 2), (3, 1)]), coords))
    exp_dur, exp_dist = fallback_matrices(coords)
    assert res.source == "osrm"
    assert "2 unreachable" in res.note
    assert np.isfinite(res.duration_matrix).all() and np.isfinite(res.distance_matrix).all()
    assert res.distance_matrix[0, 2] == pytest.approx(exp_dist[0, 2])  # patched from estimate


# --------------------------------------------------------------------------
# Failure handling -> deterministic fallback
# --------------------------------------------------------------------------


def _raise(exc):
    def mutate(request):
        raise exc
    return mutate


FAILURES = {
    "connect_error": mock_osrm(mutate=_raise(httpx.ConnectError("refused"))),
    "timeout": mock_osrm(mutate=_raise(httpx.ReadTimeout("slow"))),
    "http_500": mock_osrm(mutate=lambda r: httpx.Response(500, text="boom")),
    "code_not_ok": mock_osrm(mutate=lambda r: httpx.Response(200, json={"code": "NoTable", "message": "nope"})),
    "not_json": mock_osrm(mutate=lambda r: httpx.Response(200, text="<html>gateway</html>")),
    "missing_matrices": mock_osrm(mutate=lambda r: httpx.Response(200, json={"code": "Ok"})),
    "bad_shape": mock_osrm(mutate=lambda r: httpx.Response(200, json={"code": "Ok", "durations": [[0]], "distances": [[0]]})),
}


@pytest.mark.parametrize("name", list(FAILURES))
def test_osrm_failure_falls_back_to_deterministic_estimate(name):
    coords = munich_coords(6, seed=5)
    res = run(_fetch(FAILURES[name], coords))
    exp_dur, exp_dist = fallback_matrices(coords)
    assert res.source == "fallback"
    assert res.note
    assert np.array_equal(res.duration_matrix, exp_dur)
    assert np.array_equal(res.distance_matrix, exp_dist)


def test_use_fallback_false_raises_instead_of_estimating():
    with pytest.raises(OSRMError):
        run(_fetch(FAILURES["http_500"], munich_coords(4), use_fallback=False))


def test_truly_unreachable_server_falls_back_quickly():
    """No mock: a real connection attempt to a closed local port."""
    t0 = time.perf_counter()
    res = run(fetch_osrm_matrices_ex(munich_coords(5), "http://127.0.0.1:9", timeout_seconds=2.0))
    assert res.source == "fallback"
    assert time.perf_counter() - t0 < 3.0


def test_caller_supplied_client_is_not_closed():
    async def go():
        async with httpx.AsyncClient(transport=mock_osrm()) as client:
            await fetch_osrm_matrices_ex(munich_coords(4), "http://osrm.test", client=client)
            return client.is_closed

    assert run(go()) is False


def test_trailing_slash_in_base_url_is_handled():
    seen: list[httpx.Request] = []

    async def go():
        async with httpx.AsyncClient(transport=mock_osrm(requests=seen)) as client:
            return await fetch_osrm_matrices_ex(munich_coords(3), "http://osrm.test/", client=client)

    assert run(go()).source == "osrm"
    assert seen[0].url.path.startswith("/table/v1/driving/")  # no '//' prefix


@pytest.mark.parametrize("max_table_size", [100, 4])
def test_outside_graph_no_segment_never_returns_road_matrix(max_table_size):
    # Berlin stop on a Munich-only graph, simulated by a NoSegment reply.
    coords = [MARIENPLATZ, HAUPTBAHNHOF, PASING, (13.405, 52.52)]
    def mutate(request):
        if "13.405000,52.520000" in request.url.path:
            return httpx.Response(400, json={"code": "NoSegment",
                                             "message": "Could not find a matching segment"})
        return None

    result = run(_fetch(mock_osrm(mutate=mutate), coords,
                        max_table_size=max_table_size))
    assert result.source == "fallback"
    assert "NoSegment" in result.note
    assert "graph coverage" in result.note
    assert "13.405" not in result.note
    assert np.array_equal(result.distance_matrix, fallback_matrices(coords)[1])
    with pytest.raises(OSRMError, match="NoSegment"):
        run(_fetch(mock_osrm(mutate=mutate), coords,
                   max_table_size=max_table_size, use_fallback=False))


@pytest.mark.parametrize("status", [200, 400])
def test_geometry_snap_radius_and_provenance(status):
    coords = [MARIENPLATZ, HAUPTBAHNHOF, MARIENPLATZ]
    road = [[11.5755, 48.1374], [11.57, 48.14], [11.56, 48.1403],
            [11.57, 48.14], [11.5755, 48.1374]]

    def handler(request):
        assert request.url.params["radiuses"].split(";") == [
            str(MAX_ROAD_SNAP_DISTANCE_M)] * len(coords)
        if status == 400:
            return httpx.Response(status, json={"code": "NoSegment"})
        return httpx.Response(200, json={"code": "Ok", "routes": [
            {"geometry": {"coordinates": road}}]})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_route_geometry_ex(coords, "http://osrm.test", client=client)

    geometry, source = run(check())
    if status == 200:
        assert source == "osrm"
        assert geometry == road
    else:
        assert source == "straight_line"
        assert geometry == [list(pair) for pair in coords]
