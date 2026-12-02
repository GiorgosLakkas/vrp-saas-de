"""
Async client for OSRM matrix extraction.

Calls OSRM's `/table/v1/driving/` endpoint to build the asymmetric
`duration_matrix` (seconds) and `distance_matrix` (meters) that the solver
(app/solver/*) consumes. This is the ONLY place in the codebase that talks to
OSRM or derives distances/durations from coordinates (CLAUDE.md rule 2): once
the matrices leave this module, the solver treats them as opaque pre-computed
NumPy arrays.

Conventions:
- Coordinates are `(lon, lat)` tuples (OSRM / GeoJSON order).
- Index 0 is the depot; 1..N are customers, in the caller's order.
- Matrices are float64, C-contiguous, shape (N+1, N+1), zero diagonal.

Resilience:
- If OSRM is unreachable, times out, answers with an error, or returns a
  malformed body, a deterministic Haversine-based estimate is used instead
  (also used when no OSRM URL is configured, e.g. offline tests). The `_ex`
  variant reports which source produced the numbers so callers can say so.
- Requests larger than OSRM's table-size limit (default 100 coordinates) are
  split into source x destination blocks and fetched concurrently.
- Both table and route requests bound the per-coordinate road snap search.
  A distant address must not be silently snapped across a regional graph boundary.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional, Sequence

import httpx
import numpy as np

logger = logging.getLogger(__name__)

EARTH_RADIUS_M = 6_371_000.0
ROAD_CIRCUITY_FACTOR = 1.35
"""Straight-line -> road distance multiplier for the fallback."""
URBAN_SPEED_MS = 35.0 / 3.6
"""35 km/h in m/s, used by the fallback to turn distance into duration."""
ASYMMETRY_AMPLITUDE = 0.04
"""Fallback: distance varies by +/-4% with travel direction (a stand-in for
one-way streets / turn penalties), so d[i, j] != d[j, i]."""

DEFAULT_MAX_TABLE_SIZE = 100
MAX_ROAD_SNAP_DISTANCE_M = 1000
"""Conservative initial maximum snap search radius, not a coverage boundary."""
_MAX_CONCURRENT_REQUESTS = 4

Coordinate = tuple[float, float]


class OSRMError(RuntimeError):
    """OSRM could not provide a usable matrix."""


@dataclass
class MatrixResult:
    duration_matrix: np.ndarray
    """Seconds, shape (N+1, N+1)."""
    distance_matrix: np.ndarray
    """Meters, shape (N+1, N+1)."""
    source: str
    """"osrm" or "fallback"."""
    note: Optional[str] = None
    """Why the fallback was used / what was patched, if anything."""


# --------------------------------------------------------------------------
# Deterministic fallback
# --------------------------------------------------------------------------


def _validate(coordinates: Sequence[Coordinate]) -> np.ndarray:
    arr = np.asarray(coordinates, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[1] != 2 or arr.shape[0] == 0:
        raise ValueError("coordinates must be a non-empty list of (lon, lat) pairs")
    if not np.all(np.isfinite(arr)):
        raise ValueError("coordinates must be finite numbers")
    lon, lat = arr[:, 0], arr[:, 1]
    if np.any(np.abs(lat) > 90.0) or np.any(np.abs(lon) > 180.0):
        raise ValueError("coordinates out of range: expected (lon in [-180, 180], lat in [-90, 90])")
    return arr


def haversine_matrix_m(coordinates: Sequence[Coordinate]) -> np.ndarray:
    """Great-circle distances in meters between all (lon, lat) pairs."""
    arr = _validate(coordinates)
    lon = np.radians(arr[:, 0])
    lat = np.radians(arr[:, 1])
    dlat = lat[None, :] - lat[:, None]
    dlon = lon[None, :] - lon[:, None]
    a = np.sin(dlat / 2.0) ** 2 + np.cos(lat)[:, None] * np.cos(lat)[None, :] * np.sin(dlon / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def fallback_matrices(coordinates: Sequence[Coordinate]) -> tuple[np.ndarray, np.ndarray]:
    """Deterministic offline estimate: `(duration_matrix, distance_matrix)`.

    distance = haversine * 1.35 (road circuity) * (1 + 0.04 * sin(bearing_ij))
    duration = distance / 35 km/h

    The bearing term flips sign for the reverse direction, giving a slight,
    reproducible asymmetry (d[i, j] != d[j, i]) with no randomness.
    """
    arr = _validate(coordinates)
    lon = np.radians(arr[:, 0])
    lat = np.radians(arr[:, 1])
    dlon = lon[None, :] - lon[:, None]
    y = np.sin(dlon) * np.cos(lat)[None, :]
    x = np.cos(lat)[:, None] * np.sin(lat)[None, :] - np.sin(lat)[:, None] * np.cos(lat)[None, :] * np.cos(dlon)
    bearing = np.arctan2(y, x)  # initial bearing from i to j

    distance = haversine_matrix_m(coordinates) * ROAD_CIRCUITY_FACTOR
    distance = distance * (1.0 + ASYMMETRY_AMPLITUDE * np.sin(bearing))
    np.fill_diagonal(distance, 0.0)
    duration = distance / URBAN_SPEED_MS
    return np.ascontiguousarray(duration, dtype=np.float64), np.ascontiguousarray(distance, dtype=np.float64)


# --------------------------------------------------------------------------
# OSRM client
# --------------------------------------------------------------------------


def _coord_path(coords: Sequence[Coordinate]) -> str:
    return ";".join(f"{lon:.6f},{lat:.6f}" for lon, lat in coords)


def _snap_radiuses(coords: Sequence[Coordinate]) -> str:
    """One finite search radius per coordinate (including tiled duplicates)."""
    return ";".join([str(MAX_ROAD_SNAP_DISTANCE_M)] * len(coords))


def _raise_for_osrm_status(response: httpx.Response) -> None:
    # OSRM normally returns NoSegment with HTTP 400. Preserve the actionable
    # coverage diagnosis without including customer coordinates in this error.
    if response.status_code == 400:
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("code") == "NoSegment":
            raise OSRMError(
                f"NoSegment: at least one location cannot snap to a road "
                f"within {MAX_ROAD_SNAP_DISTANCE_M} m; check address or graph coverage"
            )
    response.raise_for_status()


async def _fetch_block(
    client: httpx.AsyncClient,
    base_url: str,
    coords: Sequence[Coordinate],
    sources: Optional[list[int]],
    destinations: Optional[list[int]],
    sem: asyncio.Semaphore,
) -> tuple[np.ndarray, np.ndarray]:
    url = f"{base_url}/table/v1/driving/{_coord_path(coords)}"
    params = {"annotations": "duration,distance", "radiuses": _snap_radiuses(coords)}
    if sources is not None:
        params["sources"] = ";".join(map(str, sources))
    if destinations is not None:
        params["destinations"] = ";".join(map(str, destinations))

    async with sem:
        response = await client.get(url, params=params)
    _raise_for_osrm_status(response)
    body = response.json()
    if body.get("code") != "Ok":
        raise OSRMError(f"OSRM answered code={body.get('code')!r}: {body.get('message', '')}")
    try:
        durations = np.array(body["durations"], dtype=np.float64)  # null -> nan
        distances = np.array(body["distances"], dtype=np.float64)
    except (KeyError, TypeError, ValueError) as exc:
        raise OSRMError(f"malformed OSRM table response: {exc}") from exc
    if durations.ndim != 2 or durations.shape != distances.shape:
        raise OSRMError("OSRM returned matrices of inconsistent shape")
    return durations, distances


async def _fetch_from_osrm(
    coordinates: Sequence[Coordinate],
    base_url: str,
    client: httpx.AsyncClient,
    max_table_size: int,
) -> tuple[np.ndarray, np.ndarray]:
    n = len(coordinates)
    sem = asyncio.Semaphore(_MAX_CONCURRENT_REQUESTS)
    duration = np.full((n, n), np.nan)
    distance = np.full((n, n), np.nan)

    if n <= max_table_size:
        d, m = await _fetch_block(client, base_url, coordinates, None, None, sem)
        if d.shape != (n, n):
            raise OSRMError(f"expected {n}x{n} matrix, got {d.shape}")
        return d, m

    # Oversized: tile the matrix into (sources x destinations) blocks whose
    # combined coordinate list fits one request.
    block = max(1, max_table_size // 2)
    index_blocks = [list(range(s, min(s + block, n))) for s in range(0, n, block)]
    jobs = []
    for src in index_blocks:
        for dst in index_blocks:
            coords = [coordinates[i] for i in src] + [coordinates[j] for j in dst]
            jobs.append((src, dst, _fetch_block(
                client, base_url, coords,
                list(range(len(src))), list(range(len(src), len(src) + len(dst))), sem)))
    results = await asyncio.gather(*(job[2] for job in jobs))
    for (src, dst, _), (d, m) in zip(jobs, results):
        if d.shape != (len(src), len(dst)):
            raise OSRMError(f"block returned {d.shape}, expected {(len(src), len(dst))}")
        duration[np.ix_(src, dst)] = d
        distance[np.ix_(src, dst)] = m
    return duration, distance


async def fetch_osrm_matrices_ex(
    coordinates: Sequence[Coordinate],
    osrm_base_url: Optional[str],
    *,
    client: Optional[httpx.AsyncClient] = None,
    timeout_seconds: float = 10.0,
    max_table_size: int = DEFAULT_MAX_TABLE_SIZE,
    use_fallback: bool = True,
) -> MatrixResult:
    """Fetch matrices and report where they came from.

    `coordinates` are `(lon, lat)`; index 0 must be the depot. Pass
    `use_fallback=False` to raise `OSRMError` instead of estimating. An empty
    `osrm_base_url` means offline mode (fallback, no network call). Entries OSRM
    reports as unreachable (null) are patched from the fallback estimate and
    noted in `MatrixResult.note`. A caller-supplied `client` is not closed.
    """
    _validate(coordinates)  # reject garbage before any network call

    def fallback(reason: str, *, configured: bool = False) -> MatrixResult:
        if not use_fallback:
            raise OSRMError(reason)
        # Offline mode is a deliberate configuration, not a fault: keep WARNING
        # for real OSRM failures so they are not buried in routine log noise.
        level = logging.INFO if configured else logging.WARNING
        logger.log(level, "using Haversine fallback (%s)", reason)
        duration, distance = fallback_matrices(coordinates)
        return MatrixResult(duration, distance, "fallback", reason)

    if not osrm_base_url:
        return fallback("no OSRM URL configured (offline mode)", configured=True)

    base_url = osrm_base_url.rstrip("/")
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout_seconds)
    try:
        duration, distance = await _fetch_from_osrm(coordinates, base_url, http, max_table_size)
    except (httpx.HTTPError, OSRMError, ValueError) as exc:
        return fallback(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
    finally:
        if owns_client:
            await http.aclose()

    note = None
    missing = ~np.isfinite(duration) | ~np.isfinite(distance)
    if missing.any():
        est_duration, est_distance = fallback_matrices(coordinates)
        duration = np.where(missing, est_duration, duration)
        distance = np.where(missing, est_distance, distance)
        note = f"{int(missing.sum())} unreachable pair(s) patched from Haversine estimate"
    np.fill_diagonal(duration, 0.0)
    np.fill_diagonal(distance, 0.0)
    return MatrixResult(
        np.ascontiguousarray(duration, dtype=np.float64),
        np.ascontiguousarray(distance, dtype=np.float64),
        "osrm",
        note,
    )


async def fetch_osrm_matrices(
    coordinates: list[Coordinate],
    osrm_base_url: str,
    **kwargs,
) -> tuple[np.ndarray, np.ndarray]:
    """Return `(duration_matrix, distance_matrix)` as float64 2D arrays
    (seconds, meters). See `fetch_osrm_matrices_ex` for options and for
    provenance information."""
    result = await fetch_osrm_matrices_ex(coordinates, osrm_base_url, **kwargs)
    return result.duration_matrix, result.distance_matrix

# --------------------------------------------------------------------------
# Road geometry (GeoJSON coordinates [lon, lat], not solver costs)
# --------------------------------------------------------------------------

async def fetch_route_geometry(
    coordinates: list[tuple[float, float]],
    osrm_base_url: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> list[list[float]]:
    """Return road geometry from OSRM, or straight waypoints on any failure.

    A route's geometry is for visualization only; it is never fed to the solver.
    Use fetch_route_geometry_ex to retain the fallback provenance.
    """
    geometry, _ = await fetch_route_geometry_ex(
        coordinates, osrm_base_url, client=client
    )
    return geometry


async def fetch_route_geometry_ex(
    coordinates: list[tuple[float, float]],
    osrm_base_url: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[list[list[float]], str]:
    """Return (geometry, 'osrm' | 'straight_line') with a safe fallback."""
    arr = _validate(coordinates)
    direct = arr.tolist()
    if len(direct) < 2 or not osrm_base_url:
        return direct, "straight_line"
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=8.0)
    try:
        response = await http.get(
            osrm_base_url.rstrip("/") + "/route/v1/driving/" +
            _coord_path(coordinates),
            params={"overview": "full", "geometries": "geojson",
                    "radiuses": _snap_radiuses(coordinates)},
        )
        _raise_for_osrm_status(response)
        payload = response.json()
        if payload.get("code") != "Ok" or not payload.get("routes"):
            raise OSRMError("route geometry unavailable")
        points = payload["routes"][0]["geometry"]["coordinates"]
        validated = _validate(points).tolist()
        if len(validated) < 2:
            raise OSRMError("empty road geometry")
        return validated, "osrm"
    except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, OSRMError) as exc:
        logger.info("Road geometry fallback: %s", exc)
        return direct, "straight_line"
    finally:
        if owns_client:
            await http.aclose()
