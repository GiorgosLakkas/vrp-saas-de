"""Persistent planning drafts, scoped by organization, with optimistic locking."""
import json
from datetime import date, datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from app.services.storage import connect
from app.db import _scope

MAX_SCENARIOS = 100
SCENARIO_LOCK = 11601203
WEEKLY_KEY = "_weekly_schedule"


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _summary(row):
    return {key: row[key] for key in ("id", "name", "revision", "created_at", "updated_at")}


def _detail(row):
    payload = json.loads(row["payload_json"])
    weekly = payload.pop(WEEKLY_KEY, {})
    return {**_summary(row), "scenario": payload, "weekly_schedule": weekly}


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
        # Keep weekday assignments for surviving IDs; new/renamed IDs are unscheduled.
        payload = dict(scenario)
        order_ids = {o["id"] for o in scenario.get("orders", [])}
        weekly = {key: days for key, days in _detail(row)["weekly_schedule"].items()
                  if key in order_ids}
        if weekly:
            payload[WEEKLY_KEY] = weekly
        db.execute(f"""
            UPDATE planning_scenarios SET name=?,payload_json=?,updated_at=?,revision=revision+1
            WHERE id=? AND revision=? AND {where}
        """, (name, json.dumps(payload, ensure_ascii=False, allow_nan=False), _now(),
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


def set_weekly_schedule(organization_id, scenario_id, revision, schedule):
    """Store template-only metadata in the existing tenant-scoped draft."""
    where, params = _scope(organization_id)
    with connect() as db:
        _lock(db)
        row = _find(db, scenario_id, organization_id)
        if row["revision"] != revision:
            raise HTTPException(409, "Scenario has changed; reload schedule")
        payload = _detail(row)["scenario"]
        ids = {order["id"] for order in payload.get("orders", [])}
        if not isinstance(schedule, dict) or len(schedule) > 250 or any(
            key not in ids or not isinstance(days, list) or not 1 <= len(days) <= 7
            or any(type(day) is not int or not 0 <= day <= 6 for day in days)
            or len(set(days)) != len(days)
            for key, days in schedule.items()
        ):
            raise HTTPException(422, "Invalid weekly schedule")
        if schedule:
            payload[WEEKLY_KEY] = {key: sorted(days) for key, days in schedule.items()}
        db.execute(f"""
            UPDATE planning_scenarios SET payload_json=?,updated_at=?,revision=revision+1
            WHERE id=? AND revision=? AND {where}
        """, (json.dumps(payload, ensure_ascii=False, allow_nan=False), _now(),
              scenario_id, revision, *params))
        return _detail(_find(db, scenario_id, organization_id))


def preview_delivery_date(organization_id, scenario_id, revision, delivery_date: date):
    """Read-only generation. Never persist, merge, optimize or dispatch orders."""
    with connect() as db:
        detail = _detail(_find(db, scenario_id, organization_id))
        if detail["revision"] != revision:
            raise HTTPException(409, "Scenario has changed; reload schedule")
        scenario = detail["scenario"]
        schedule = detail["weekly_schedule"]
        weekday = delivery_date.weekday()
        orders = [o for o in scenario.get("orders", []) if weekday in schedule.get(o["id"], [])]
        suffix = " - " + delivery_date.isoformat()
        scenario["scenario_name"] = detail["name"][:120-len(suffix)] + suffix
        scenario["orders"] = orders
        return {"template_id": scenario_id, "template_revision": revision,
                "delivery_date": delivery_date.isoformat(), "weekday": weekday,
                "order_count": len(orders), "scenario": scenario}
