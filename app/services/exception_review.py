"""Append-only dispatcher dispositions of terminal delivery exceptions."""
from fastapi import HTTPException

from app.services import dispatch, lifecycle, storage

ACTIONS = frozenset(("retry_planned", "customer_contact_required", "closed_no_retry"))
COLUMNS = ("event_id", "actor_id", "action", "recorded_at")


def _decision(row):
    return {key: row[key] for key in COLUMNS}


def list_decisions(db, owner, dispatch_id):
    rows = db.execute("""
        SELECT d.* FROM delivery_exception_decisions d
        JOIN delivery_events e ON e.id=d.event_id AND e.organization_id=d.organization_id
        WHERE d.organization_id=? AND e.dispatch_id=?
        ORDER BY e.vehicle_id,e.stop_sequence,e.version
    """, (owner, dispatch_id)).fetchall()
    return [_decision(row) for row in rows]


def record(actor, dispatch_id, event_id, action):
    if action not in ACTIONS:
        raise HTTPException(422, "Invalid exception decision")
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner = dispatch._writer(db, actor)
        release = dispatch._find(db, owner, dispatch_id)
        if release["status"] != "released":
            raise HTTPException(409, "Dispatch is not released")
        event = db.execute("""
            SELECT status FROM delivery_events
            WHERE organization_id=? AND dispatch_id=? AND id=?
        """, (owner, dispatch_id, event_id)).fetchone()
        if event is None:
            raise HTTPException(404, "Delivery event not found")
        if event["status"] not in ("failed", "skipped"):
            raise HTTPException(409, "Delivery event is not an exception")
        existing = db.execute("""
            SELECT * FROM delivery_exception_decisions WHERE organization_id=? AND event_id=?
        """, (owner, event_id)).fetchone()
        if existing is not None:
            if existing["action"] != action:
                raise HTTPException(409, "Exception already has a different decision")
            return _decision(existing)
        db.execute("""
            INSERT INTO delivery_exception_decisions(event_id,organization_id,actor_id,action,recorded_at)
            VALUES (?,?,?,?,?)
        """, (event_id, owner, actor.account_id, action, dispatch._now()))
        return _decision(db.execute("""
            SELECT * FROM delivery_exception_decisions WHERE organization_id=? AND event_id=?
        """, (owner, event_id)).fetchone())
