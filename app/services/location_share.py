"""Opt-in, short-lived location check-ins for a single explicitly enabled pilot.

No location history, disk persistence, backup, external routing or background
collection. Process-local cache; single API process only.
"""
import math
import os
import time
from datetime import datetime, timezone
from threading import Lock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from app.services import auth, dispatch, drivers, lifecycle, storage

TTL_SECONDS = 300
MAX_ENTRIES = 1000
_lock = Lock()
_entries = {}


def enabled():
    return auth.enabled() and bool(os.environ.get("ROUTEPILOT_LOCATION_PILOT_ORG", "").strip())


def enabled_for(owner):
    return enabled() and owner == os.environ.get("ROUTEPILOT_LOCATION_PILOT_ORG", "").strip()


def operational_date():
    try:
        return datetime.now(ZoneInfo("Europe/Berlin")).date().isoformat()
    except ZoneInfoNotFoundError:
        return None


def _prune(now):
    for key in list(_entries):
        if _entries[key]["expires"] <= now or not enabled_for(key[0]):
            del _entries[key]


def sweep():
    with _lock:
        _prune(time.monotonic())


def clear():
    with _lock:
        _entries.clear()


def _assignment(db, access, assignment_id):
    if not isinstance(access, drivers.SessionAccess):
        raise HTTPException(403, "Driver browser session required")
    driver = drivers._access(db, access)
    owner = driver["organization_id"]
    if not enabled_for(owner):
        raise HTTPException(404, "Location sharing unavailable")
    lifecycle.organization(db, owner, lock=True, require_active=True)
    driver = drivers._access(db, access)
    row = db.execute(drivers._active_query()+" AND a.id=?",
                     (owner, driver["id"], assignment_id)).fetchone()
    if row is None:
        raise HTTPException(404, "Assigned route not found")
    return owner, row


def share(access, assignment_id, body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner, row = _assignment(db, access, assignment_id)
        if row["delivery_date"] != operational_date():
            raise HTTPException(409, "Location sharing is limited to the delivery date")
        now = time.monotonic()
        key = (owner, row["dispatch_id"], assignment_id)
        with _lock:
            _prune(now)
            if key not in _entries and len(_entries) >= MAX_ENTRIES:
                raise HTTPException(429, "Location cache full")
            _entries[key] = {
                "session": access.digest, "expires": now + TTL_SECONDS,
                "vehicle_id": row["vehicle_id"],
                "latitude": round(body.latitude, 3),
                "longitude": round(body.longitude, 3),
                "accuracy_m": math.ceil(body.accuracy_m + 100),
                "received_at": datetime.now(timezone.utc).isoformat(),
            }
    return {"ok": True, "expires_in_seconds": TTL_SECONDS}


def withdraw(access, assignment_id):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner, row = _assignment(db, access, assignment_id)
        with _lock:
            _entries.pop((owner, row["dispatch_id"], assignment_id), None)
    return {"ok": True}


def company_positions(db, actor, release):
    owner = dispatch._tenant(actor)
    if not enabled_for(owner) or actor.role not in ("admin", "dispatcher"):
        return {}
    account = db.execute("SELECT active,role FROM accounts WHERE organization_id=? AND id=?",
                         (owner, actor.account_id)).fetchone()
    if account is None or not account["active"] or account["role"] not in ("admin", "dispatcher"):
        return {}
    if release["status"] != "released" or release["delivery_date"] != operational_date():
        return {"location_checkins": []}
    rows = db.execute("""
        SELECT id,driver_id FROM driver_assignments
        WHERE organization_id=? AND dispatch_id=? AND revoked_at IS NULL
    """, (owner, release["id"])).fetchall()
    now = time.monotonic()
    with _lock:
        _prune(now)
        candidates = [(row["driver_id"], dict(_entries[key]))
                      for row in rows
                      if (key := (owner, release["id"], row["id"])) in _entries]
    result = []
    for driver_id, item in candidates:
        try:
            driver = drivers._session_actor(db, item["session"])
        except HTTPException:
            continue
        if driver["organization_id"] != owner or driver["id"] != driver_id:
            continue
        remaining = max(0, int(item["expires"] - time.monotonic()))
        if remaining:
            result.append({key: item[key] for key in
                           ("vehicle_id", "latitude", "longitude", "accuracy_m", "received_at")}
                          | {"expires_in_seconds": remaining})
    return {"location_checkins": result}
