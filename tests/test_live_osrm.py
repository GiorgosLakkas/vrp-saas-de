"""Optional integration smoke test against a REAL self-hosted Bavarian OSRM.

Run explicitly:
    OSRM_BASE_URL=http://localhost:5000 pytest tests/test_live_osrm.py -v

With no URL this file is skipped; CI mocks remain the default. A passing
mock is not evidence of live road-routing accuracy. Never use a public OSRM
demo server for load testing. This requires a graph covering Munich.
"""
import asyncio
import os

import numpy as np
import pytest

from app.services.osrm import OSRMError, fetch_osrm_matrices_ex, fetch_route_geometry_ex


@pytest.mark.skipif(not os.environ.get("OSRM_BASE_URL"),
                    reason="Set OSRM_BASE_URL to run against live Bavaria graph")
def test_real_osrm_munich_matrix_and_route_geometry():
    url = os.environ["OSRM_BASE_URL"]
    locations = [
        (11.5820, 48.1351),  # Munich centre
        (11.5637, 48.1481),  # Maxvorstadt
        (11.6030, 48.1322),  # Haidhausen
        (11.5439, 48.1181),  # Sendling
    ]

    async def check():
        data = await fetch_osrm_matrices_ex(
            locations, url, timeout_seconds=15, use_fallback=False,
        )
        assert data.source == "osrm"
        # A nonempty note can mean unreachable pairs patched with straight
        # line estimates. Report that as smoke failure, not a road-only matrix.
        assert data.note is None, data.note
        assert data.duration_matrix.shape == (4, 4)
        assert data.distance_matrix.shape == (4, 4)
        assert np.all(np.isfinite(data.duration_matrix))
        assert np.all(np.isfinite(data.distance_matrix))
        assert np.allclose(np.diag(data.duration_matrix), 0)
        assert np.allclose(np.diag(data.distance_matrix), 0)
        assert np.all(data.duration_matrix[~np.eye(4, dtype=bool)] > 0)
        assert np.all(data.distance_matrix[~np.eye(4, dtype=bool)] > 0)
        geometry, source = await fetch_route_geometry_ex(
            [locations[0], locations[1], locations[2], locations[0]], url,
        )
        assert source == "osrm", "Returned fallback geometry instead of roads"
        assert len(geometry) > 4
        assert all(len(pair) == 2 for pair in geometry)

    asyncio.run(check())


@pytest.mark.skipif(not os.environ.get("OSRM_BASE_URL") or
                    os.environ.get("ROUTEPILOT_TEST_REGIONAL_OSRM") != "1",
                    reason="Explicitly opt in only with a Bavaria-only graph")
def test_regional_osrm_rejects_distant_berlin_stop():
    url = os.environ["OSRM_BASE_URL"]
    coords = [(11.5820, 48.1351), (13.4050, 52.5200)]

    async def check():
        with pytest.raises(OSRMError, match="NoSegment"):
            await fetch_osrm_matrices_ex(coords, url, use_fallback=False)
        matrix = await fetch_osrm_matrices_ex(coords, url)
        assert matrix.source == "fallback"
        assert "NoSegment" in matrix.note
        geometry, source = await fetch_route_geometry_ex(coords, url)
        assert source == "straight_line"
        assert geometry == [list(point) for point in coords]

    asyncio.run(check())
