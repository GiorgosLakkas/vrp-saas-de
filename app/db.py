"""Stable repository API for SQLite and optional PostgreSQL storage."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.services.storage import DEFAULT_DATABASE_PATH, database_path, connect as _connect

MAX_RUN_HISTORY = 25


def _scope(organization_id):
    return ('organization_id IS NULL', ()) if organization_id is None else ('organization_id = ?', (organization_id,))


def initialize_database() -> None:
    with _connect():
        pass


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _profile(row) -> dict[str, Any]:
    return {
        "id": row["id"], "name": row["name"], "created_at": row["created_at"],
        "depot": json.loads(row["depot_json"]),
        "vehicles": json.loads(row["vehicles_json"]),
        "solver_config": json.loads(row["solver_config_json"]),
    }


def list_profiles(organization_id=None) -> list[dict[str, Any]]:
    with _connect() as db:
        where, params = _scope(organization_id)
        rows = db.execute(f"SELECT * FROM fleet_profiles WHERE {where} ORDER BY id DESC", params).fetchall()
        return [_profile(row) for row in rows]


def add_profile(name: str, depot: dict, vehicles: list[dict], solver_config: dict, *, organization_id=None) -> dict:
    with _connect() as db:
        profile_id = db.insert_id(
            """INSERT INTO fleet_profiles
            (name, depot_json, vehicles_json, solver_config_json, created_at, organization_id)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (name, _json(depot), _json(vehicles), _json(solver_config), _timestamp(), organization_id),
        )
        row = db.execute("SELECT * FROM fleet_profiles WHERE id=?", (profile_id,)).fetchone()
        return _profile(row)


def remove_profile(profile_id: int, organization_id=None) -> bool:
    with _connect() as db:
        where, params = _scope(organization_id)
        cursor = db.execute(f"DELETE FROM fleet_profiles WHERE id=? AND {where}", (profile_id, *params))
        return cursor.rowcount != 0


def _run_summary(row) -> dict[str, Any]:
    return {
        "id": row["id"], "created_at": row["created_at"],
        "scenario_name": row["scenario_name"], "order_count": row["order_count"],
        "initial_distance_km": row["initial_distance_km"],
        "optimized_distance_km": row["optimized_distance_km"],
        "savings_percent": row["savings_percent"], "feasible": bool(row["feasible"]),
    }


def add_run(scenario_name: str, request: dict, response: dict, *, organization_id=None) -> int:
    """Atomically write and prune, newest 25 only, across process restarts."""
    with _connect() as db:
        return insert_run(db, scenario_name, request, response, organization_id=organization_id)


def insert_run(db, scenario_name, request, response, *, organization_id=None):
    """Insert and prune within the caller's transaction."""
    db.serialize_run_history()
    run_id = db.insert_id(
        """INSERT INTO optimization_runs (
            created_at, scenario_name, order_count, initial_distance_km,
            optimized_distance_km, savings_percent, feasible,
            request_json, response_json, organization_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (_timestamp(), scenario_name, len(request["orders"]),
         response["initial_distance_km"], response["optimized_distance_km"],
         response["savings_percent"], int(response["feasible"]),
         _json(request), _json(response), organization_id),
    )
    where, params = _scope(organization_id)
    db.execute(
        f"""DELETE FROM optimization_runs WHERE {where} AND id NOT IN
           (SELECT id FROM optimization_runs WHERE {where} ORDER BY id DESC LIMIT ?)""",
        (*params, *params, MAX_RUN_HISTORY),
    )
    return run_id


def list_runs(organization_id=None) -> list[dict[str, Any]]:
    with _connect() as db:
        where, params = _scope(organization_id)
        rows = db.execute(
            f"""SELECT id, created_at, scenario_name, order_count,
                      initial_distance_km, optimized_distance_km, savings_percent,
                      feasible FROM optimization_runs WHERE {where} ORDER BY id DESC LIMIT ?""",
            (*params, MAX_RUN_HISTORY),
        ).fetchall()
        return [_run_summary(row) for row in rows]


def get_run(run_id: int, organization_id=None) -> dict[str, Any] | None:
    with _connect() as db:
        where, params = _scope(organization_id)
        row = db.execute(f"SELECT * FROM optimization_runs WHERE id=? AND {where}", (run_id, *params)).fetchone()
        if row is None:
            return None
        return {
            **_run_summary(row),
            "request": json.loads(row["request_json"]),
            "response": json.loads(row["response_json"]),
        }
