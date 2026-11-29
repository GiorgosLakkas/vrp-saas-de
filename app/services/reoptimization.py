"""Advisory recovery calculation for a confirmed depot restart."""
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from app.api.routes import OptimizationRequest
from app.services import dispatch, drivers, execution, execution_timing, lifecycle, storage


def clock():
    return datetime.now(timezone.utc)


def build_request(release, snapshot, route, progress, body, now):
    try:
        zone = ZoneInfo(execution_timing.ZONE)
    except ZoneInfoNotFoundError:
        raise HTTPException(409, "Operational timezone unavailable") from None
    start = execution_timing._start(release, zone)
    if start is None or now.astimezone(zone).date().isoformat() != release["delivery_date"]:
        raise HTTPException(409, "Preview requires a valid current delivery date")
    restart = now + timedelta(minutes=body.restart_delay_minutes)
    if restart.astimezone(zone).date().isoformat() != release["delivery_date"]:
        raise HTTPException(409, "Restart must be on the delivery date")
    departure = math.ceil((restart-start).total_seconds())
    if departure < route["depot_departure_seconds"] or not 0 <= departure <= 86400:
        raise HTTPException(409, "Restart is outside the planned operating period")
    if any(s["status"] == "arrived" for s in progress["stops"]):
        raise HTTPException(409, "Resolve arrived stops before preview")
    pending = [s["order_id"] for s in progress["stops"] if s["status"] == "pending"]
    if not pending:
        raise HTTPException(409, "No pending stops")
    source = snapshot["request"]
    vehicle = next(v for v in source["vehicles"] if v["id"] == route["vehicle_id"])
    remaining = body.remaining_shift_minutes * 60
    if vehicle["max_shift_seconds"] is not None:
        remaining = min(remaining, vehicle["max_shift_seconds"] -
                        (departure - route["depot_departure_seconds"]))
    if remaining <= 0:
        raise HTTPException(409, "No remaining modeled shift time")
    orders = {o["id"]:o for o in source["orders"]}
    config = dict(source["solver_config"], earliest_departure_seconds=departure,
                  latest_departure_seconds=departure,
                  time_limit_seconds=min(5.0, source["solver_config"]["time_limit_seconds"]))
    request = OptimizationRequest.model_validate({
        "depot":source["depot"], "vehicles":[dict(vehicle,max_shift_seconds=remaining)],
        "orders":[orders[oid] for oid in pending], "solver_config":config,
        "scenario_name":"Recovery preview",
    })
    return request, start + timedelta(seconds=departure)


def _context(db, actor, dispatch_id, vehicle_id):
    owner = dispatch._tenant(actor)
    lifecycle.organization(db, owner, require_active=True)
    account = db.execute("SELECT active,role FROM accounts WHERE organization_id=? AND id=?",
                         (owner, actor.account_id)).fetchone()
    if account is None or not account["active"] or account["role"] not in ("admin","dispatcher"):
        raise HTTPException(403, "Dispatcher access required")
    release = dispatch._find(db,owner,dispatch_id)
    if release["status"] != "released":
        raise HTTPException(409, "Dispatch is not released")
    snapshot = json.loads(release["snapshot_json"])
    route = next((r for r in snapshot["response"]["routes"] if r["vehicle_id"]==vehicle_id),None)
    if route is None:
        raise HTTPException(404, "Vehicle route not found")
    events = execution._events(db,owner,dispatch_id,vehicle_id)
    assignments = [dict(row) for row in db.execute(
        """SELECT id,driver_id,revoked_at FROM driver_assignments
           WHERE organization_id=? AND dispatch_id=? AND vehicle_id=? ORDER BY id""",
        (owner,dispatch_id,vehicle_id)).fetchall()]
    token = hashlib.sha256(dispatch._json([release["revision"],events,assignments]).encode()).hexdigest()
    return release,snapshot,route,execution._progress(route,events),token


def prepare(actor, dispatch_id, body):
    if not body.confirm_depot_restart:
        raise HTTPException(422, "Depot restart confirmation required")
    with storage.connect() as db:
        drivers._read_transaction(db)
        release,snapshot,route,progress,token = _context(db,actor,dispatch_id,body.vehicle_id)
        request,restart = build_request(release,snapshot,route,progress,body,clock())
        return request,restart,token


def verify_current(actor, dispatch_id, vehicle_id, token, restart):
    with storage.connect() as db:
        drivers._read_transaction(db)
        release,_,_,_,current = _context(db,actor,dispatch_id,vehicle_id)
        now=clock()
        if (current != token or now >= restart
                or now.astimezone(ZoneInfo(execution_timing.ZONE)).date().isoformat() != release["delivery_date"]):
            raise HTTPException(409, "Recovery preview changed or restart expired; recalculate")


def summarize(request, result, restart, dispatch_id, token):
    response=result.model_dump(mode="json")
    try:
        dispatch._eligible(request,response,True)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        eligible=False
    else:
        eligible=True
    route = response["routes"][0] if eligible else None
    return {
        "dispatch_id":dispatch_id, "vehicle_id":request.vehicles[0].id,
        "advisory_only":True, "state_token":token,
        "restart_at":restart.isoformat(), "pending_order_ids":[o.id for o in request.orders],
        "remaining_shift_seconds":request.vehicles[0].max_shift_seconds,
        "candidate_found":eligible, "matrix_source":response["matrix_source"],
        "warnings":response["warnings"], "candidate":({
            "stop_ids":route["stop_ids"],"distance_km":route["total_distance_km"],
            "duration_seconds":route["total_duration_seconds"],
            "stops":[{"order_id":s["id"],"arrival_seconds":s["arrival_seconds"]}
                     for s in route["stops_detail"]],
        } if route is not None else None),
    }
