"""Synthetic *asymmetric* precomputed benchmark matrices.

No geographic distances, HTTP, SQL or production service dependencies.
These are NOT OSRM matrices, Solomon/CVRPLIB instances or real German roads.
A fixed NumPy seed reproduces the same instance on the same NumPy version.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Literal

import numpy as np

Profile = Literal["capacity", "time_windows", "mixed_shift", "overflow"]
PROFILES: tuple[Profile, ...] = (
    "capacity", "time_windows", "mixed_shift", "overflow"
)


@dataclass(frozen=True)
class BenchmarkCase:
    profile: Profile
    size: int
    seed: int
    distance_matrix: np.ndarray
    duration_matrix: np.ndarray
    demands: np.ndarray
    service_times: np.ndarray
    capacities: tuple[float, ...]
    shift_limits: tuple[float, ...]
    earliest: np.ndarray | None
    latest: np.ndarray | None
    priorities: tuple[int, ...]
    departure_min: float
    departure_max: float
    breaks: bool


def make_case(size: int, seed: int, profile: Profile = "capacity") -> BenchmarkCase:
    """Generate a repeatable, bounded challenge with explicit assumptions."""
    if not isinstance(size, int) or not 2 <= size <= 1000:
        raise ValueError("size must be an integer from 2 to 1000")
    if not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a nonnegative integer")
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile}")

    # Seed changes per profile, but uses no salted Python hash().
    code = PROFILES.index(profile) + 1
    rng = np.random.default_rng(np.random.SeedSequence([seed, size, code]))
    # Synthetic local coordinates in arbitrary *metres*. This is a toy
    # Manhattan network approximation, NOT road routing or haversine.
    coords = rng.uniform(0.0, 8500.0, size=(size + 1, 2))
    delta = np.abs(coords[:, None, :] - coords[None, :, :]).sum(axis=2)
    factor = rng.uniform(0.90, 1.22, size=(size + 1, size + 1))
    distance = (delta + 130.0) * factor
    np.fill_diagonal(distance, 0.0)
    speed_m_s = rng.uniform(7.0, 12.0, size=(size + 1, size + 1))
    duration = distance / speed_m_s
    np.fill_diagonal(duration, 0.0)

    demands = np.zeros(size + 1, dtype=np.float64)
    demands[1:] = rng.integers(2, 10, size=size)
    service = np.zeros(size + 1, dtype=np.float64)
    service[1:] = rng.integers(120, 421, size=size)

    vehicle_count = min(30, max(2, ceil(size / (30 if profile == "overflow" else 10))))
    total_demand = float(demands.sum())
    if profile == "overflow":
        # Intentionally under-provisioned; the target is *partial* service.
        base = max(10, ceil(total_demand / (vehicle_count * 1.8)))
    else:
        base = max(30, ceil(total_demand / (vehicle_count * 0.80)))
    capacities = tuple(float(round(base * (1.35 if k % 3 == 0 else 1.0)))
                       for k in range(vehicle_count))
    capacities = tuple(sorted(capacities, reverse=True))

    windows = profile in {"time_windows", "mixed_shift"}
    earliest = latest = None
    if windows:
        earliest = np.zeros(size + 1, dtype=np.float64)
        latest = np.full(size + 1, np.inf, dtype=np.float64)
        earliest[1:] = rng.uniform(0.0, 3.0 * 3600, size=size)
        latest[1:] = earliest[1:] + rng.uniform(
            4.0 * 3600 if profile == "time_windows" else 7.0 * 3600,
            8.0 * 3600 if profile == "time_windows" else 10.0 * 3600, size=size,
        )

    if profile == "capacity":
        shifts = tuple([1.0e9] * vehicle_count)
    elif profile == "mixed_shift":
        shifts = tuple(7.5 * 3600 if k % 2 else 10.0 * 3600
                       for k in range(vehicle_count))
    else:
        shifts = tuple([10.0 * 3600] * vehicle_count)

    priorities = tuple(int(x) for x in rng.integers(0, 4, size=size))
    for matrix in (distance, duration):
        matrix.setflags(write=False)

    return BenchmarkCase(
        profile=profile,
        size=size, seed=seed, distance_matrix=distance,
        duration_matrix=duration, demands=demands, service_times=service,
        capacities=capacities, shift_limits=shifts, earliest=earliest,
        latest=latest, priorities=priorities,
        departure_min=0.0,
        departure_max=(2.0 * 3600 if windows else 0.0),
        breaks=profile == "mixed_shift",
    )
