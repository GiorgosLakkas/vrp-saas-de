"""Business indicators for retained optimization attempts, never actual savings.

The reference is the solver's initial construction, not historical driver
routes. Partial/infeasible runs are excluded from distance comparisons.
"""
from __future__ import annotations

import json
import math
from statistics import median

from app.db import _scope, MAX_RUN_HISTORY
from app.services.storage import connect


def _number(value):
    return (isinstance(value, (float, int)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0)


def classify(response, order_count):
    """Only complete, feasible, internally consistent snapshots qualify."""
    served = response.get("served_orders_count")
    unassigned = response.get("unassigned_orders_count")
    if (response.get("feasible") is not True
            or response.get("served_routes_feasible") is not True
            or type(served) is not int or type(unassigned) is not int
            or served != order_count or order_count <= 0 or unassigned != 0
            or response.get("unassigned_orders") != []):
        return None
    initial = response.get("initial_distance_km")
    optimized = response.get("optimized_distance_km")
    actual = response.get("served_distance_km")
    if (not all(_number(v) for v in (initial, optimized, actual))
            or initial <= 0 or not math.isclose(actual, optimized, rel_tol=1e-8, abs_tol=1e-6)):
        return None
    source = response.get("matrix_source")
    if source not in ("osrm", "fallback"):
        return None
    return source


def summarize(rows):
    buckets = {source: {"count": 0, "initial_km": 0.0, "optimized_km": 0.0}
               for source in ("osrm", "fallback")}
    attempts = full = unknown = 0
    runtime = []
    for row in rows:
        attempts += 1
        response = json.loads(row["response_json"])
        count = row["order_count"]
        if (response.get("feasible") is True
                and response.get("served_routes_feasible") is True
                and response.get("served_orders_count") == count
                and response.get("unassigned_orders_count") == 0
                and response.get("unassigned_orders") == []):
            full += 1
        else:
            if not all(key in response for key in ("served_orders_count", "unassigned_orders_count", "served_routes_feasible", "unassigned_orders")):
                unknown += 1
        if _number(response.get("solve_time_ms")):
            runtime.append(response["solve_time_ms"])
        source = classify(response, count)
        if source:
            bucket = buckets[source]
            bucket["count"] += 1
            bucket["initial_km"] += response["initial_distance_km"]
            bucket["optimized_km"] += response["optimized_distance_km"]
    for bucket in buckets.values():
        bucket["distance_change_km"] = bucket["initial_km"] - bucket["optimized_km"]
        bucket["distance_change_percent"] = (100 * bucket["distance_change_km"] / bucket["initial_km"]
                                              if bucket["initial_km"] > 0 else None)
    return {
        "attempts": attempts, "fully_served_feasible": full,
        "other_attempts": attempts - full - unknown, "unknown_outcomes": unknown,
        "comparison_excluded": attempts - sum(b["count"] for b in buckets.values()),
        "median_solve_time_ms": median(runtime) if runtime else None,
        "matrix_groups": buckets, "history_limit": MAX_RUN_HISTORY,
    }


def overview(organization_id):
    where, params = _scope(organization_id)
    with connect() as db:
        rows = db.execute(
            f"SELECT order_count,response_json FROM optimization_runs WHERE {where} ORDER BY id DESC LIMIT ?",
            (*params, MAX_RUN_HISTORY),
        ).fetchall()
        counts = {}
        for table in ("fleet_profiles", "planning_scenarios"):
            counts[table] = db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params).fetchone()["n"]
    return {**summarize(rows), "saved_profiles": counts["fleet_profiles"],
            "saved_scenarios": counts["planning_scenarios"]}
