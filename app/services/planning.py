"""Persistent planning drafts, scoped by organization, with optimistic locking."""
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from app.services.storage import connect
from app.db import _scope

MAX_SCENARIOS = 100
SCENARIO_LOCK = 11601203


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _summary(row):
    return {key: row[key] for key in ("id", "name", "revision", "created_at", "updated_at")}


def _detail(row):
    return {**_summary(row), "scenario": json.loads(row["payload_json"])}


def _find(db, scenario_id, organization_id):
    where, params = _scope(organization_id)
    row = db.execute(f"SELECT * FROM planning_scenarios WHERE id=? AND {where}",
                     (scenario_id, *params)).fetchone()
    if row is None:
        raise HTTPException(404, "Scenario not found")
    return row


def _lock(db):
    if db.postgres:
        db.execute("SELECT pg_advisory_xact_lock(?)", (SCENARIO_LOCK,))
    else:
        db.execute("BEGIN IMMEDIATE")


def list_scenarios(organization_id):
    where, params = _scope(organization_id)
    with connect() as db:
        rows = db.execute(
            f"SELECT id,name,revision,created_at,updated_at FROM planning_scenarios WHERE {where} ORDER BY updated_at DESC,id DESC",
            params,
        ).fetchall()
        return [_summary(row) for row in rows]


def get_scenario(organization_id, scenario_id):
    with connect() as db:
        return _detail(_find(db, scenario_id, organization_id))


def create_scenario(organization_id, name, scenario):
    where, params = _scope(organization_id)
    with connect() as db:
        _lock(db)
        count = db.execute(f"SELECT COUNT(*) AS n FROM planning_scenarios WHERE {where}", params).fetchone()["n"]
        if count >= MAX_SCENARIOS:
            raise HTTPException(409, "Saved scenario limit reached")
        scenario_id, now = uuid4().hex, _now()
        db.execute("""
            INSERT INTO planning_scenarios(id,organization_id,name,revision,created_at,updated_at,payload_json)
            VALUES (?,?,?,1,?,?,?)
        """, (scenario_id, organization_id, name, now, now,
              json.dumps(scenario, ensure_ascii=False, allow_nan=False)))
        return _detail(_find(db, scenario_id, organization_id))


def update_scenario(organization_id, scenario_id, revision, name, scenario):
    where, params = _scope(organization_id)
    with connect() as db:
        _lock(db)
        row = _find(db, scenario_id, organization_id)
        if row["revision"] != revision:
            raise HTTPException(409, "Scenario has changed; reload or save as a copy")
        db.execute(f"""
            UPDATE planning_scenarios SET name=?,payload_json=?,updated_at=?,revision=revision+1
            WHERE id=? AND revision=? AND {where}
        """, (name, json.dumps(scenario, ensure_ascii=False, allow_nan=False), _now(),
              scenario_id, revision, *params))
        return _detail(_find(db, scenario_id, organization_id))


def delete_scenario(organization_id, scenario_id, revision):
    where, params = _scope(organization_id)
    with connect() as db:
        _lock(db)
        row = _find(db, scenario_id, organization_id)
        if row["revision"] != revision:
            raise HTTPException(409, "Scenario has changed; reload before deleting")
        db.execute(f"DELETE FROM planning_scenarios WHERE id=? AND revision=? AND {where}",
                   (scenario_id, revision, *params))
