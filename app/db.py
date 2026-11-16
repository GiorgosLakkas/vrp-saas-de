"""Zero-configuration, single-installation SQLite storage for RoutePilot.

Every call opens its own short-lived connection. DATABASE_PATH is read for each
operation, so pytest and deployments can isolate data with an environment
override. Keep this service independent of the solver and of HTTP.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DATABASE_PATH = Path(__file__).resolve().parents[1] / "data" / "routepilot.db"
MAX_RUN_HISTORY = 25


def database_path() -> Path:
    return Path(os.environ.get("DATABASE_PATH") or DEFAULT_DATABASE_PATH).expanduser()


@contextmanager
def _connect():
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("""
        CREATE TABLE IF NOT EXISTS fleet_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            depot_json TEXT NOT NULL,
            vehicles_json TEXT NOT NULL,
            solver_config_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS optimization_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            scenario_name TEXT NOT NULL,
            order_count INTEGER NOT NULL,
            initial_distance_km REAL NOT NULL,
            optimized_distance_km REAL NOT NULL,
            savings_percent REAL NOT NULL,
            feasible INTEGER NOT NULL,
            request_json TEXT NOT NULL,
            response_json TEXT NOT NULL
        )
    """)
    db.commit()
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize_database() -> None:
    with _connect():
        pass


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _profile(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"], "name": row["name"], "created_at": row["created_at"],
        "depot": json.loads(row["depot_json"]),
        "vehicles": json.loads(row["vehicles_json"]),
        "solver_config": json.loads(row["solver_config_json"]),
    }


def list_profiles() -> list[dict[str, Any]]:
    with _connect() as db:
        rows = db.execute("SELECT * FROM fleet_profiles ORDER BY id DESC").fetchall()
        return [_profile(row) for row in rows]


def add_profile(name: str, depot: dict, vehicles: list[dict], solver_config: dict) -> dict:
    with _connect() as db:
        cursor = db.execute(
            """INSERT INTO fleet_profiles
            (name, depot_json, vehicles_json, solver_config_json, created_at)
            VALUES (?, ?, ?, ?, ?)""",
            (name, _json(depot), _json(vehicles), _json(solver_config), _timestamp()),
        )
        row = db.execute("SELECT * FROM fleet_profiles WHERE id=?", (cursor.lastrowid,)).fetchone()
        return _profile(row)


def remove_profile(profile_id: int) -> bool:
    with _connect() as db:
        cursor = db.execute("DELETE FROM fleet_profiles WHERE id=?", (profile_id,))
        return cursor.rowcount != 0


def _run_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"], "created_at": row["created_at"],
        "scenario_name": row["scenario_name"], "order_count": row["order_count"],
        "initial_distance_km": row["initial_distance_km"],
        "optimized_distance_km": row["optimized_distance_km"],
        "savings_percent": row["savings_percent"], "feasible": bool(row["feasible"]),
    }


def add_run(scenario_name: str, request: dict, response: dict) -> int:
    """Atomically write and prune, newest 25 only, across process restarts."""
    with _connect() as db:
        cursor = db.execute(
            """INSERT INTO optimization_runs (
                created_at, scenario_name, order_count, initial_distance_km,
                optimized_distance_km, savings_percent, feasible,
                request_json, response_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (_timestamp(), scenario_name, len(request["orders"]),
             response["initial_distance_km"], response["optimized_distance_km"],
             response["savings_percent"], int(response["feasible"]),
             _json(request), _json(response)),
        )
        db.execute(
            """DELETE FROM optimization_runs WHERE id NOT IN
               (SELECT id FROM optimization_runs ORDER BY id DESC LIMIT ?)""",
            (MAX_RUN_HISTORY,),
        )
        return int(cursor.lastrowid)


def list_runs() -> list[dict[str, Any]]:
    with _connect() as db:
        rows = db.execute(
            """SELECT id, created_at, scenario_name, order_count,
                      initial_distance_km, optimized_distance_km, savings_percent,
                      feasible FROM optimization_runs ORDER BY id DESC LIMIT ?""",
            (MAX_RUN_HISTORY,),
        ).fetchall()
        return [_run_summary(row) for row in rows]


def get_run(run_id: int) -> dict[str, Any] | None:
    with _connect() as db:
        row = db.execute("SELECT * FROM optimization_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        return {
            **_run_summary(row),
            "request": json.loads(row["request_json"]),
            "response": json.loads(row["response_json"]),
        }
