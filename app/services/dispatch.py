"""Tenant-scoped immutable dispatch snapshots; never trust client route data."""
from datetime import datetime, timezone
import hashlib
import json
import math
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.routes import BREAK_REVIEW_ADVISORY, OptimizationRequest
from app.services import lifecycle, planning, storage, booking_allocations, booking_outcomes

MAX_RELEASES = 1000
SUMMARY = ("id","source_run_id","scenario_id","scenario_revision","delivery_date",
           "shift_start","status","revision","approved_by","created_at","break_reviewed",
           "cancelled_at","cancelled_by")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _json(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(",",":"))


def _summary(row):
    out = {k:row[k] for k in SUMMARY}
    out["break_reviewed"] = bool(out["break_reviewed"])
    return out


def _detail(row):
    return {**_summary(row),"snapshot":json.loads(row["snapshot_json"])}


def _tenant(actor):
    if actor.organization_id is None or actor.account_id is None:
        raise HTTPException(403,"Dispatch requires an authenticated company")
    return actor.organization_id


def _writer(db,actor):
    owner = _tenant(actor)
    lifecycle.organization(db,owner,lock=True,require_active=True)
    row = db.execute("SELECT role,active FROM accounts WHERE id=? AND organization_id=?",
                     (actor.account_id,owner)).fetchone()
    if row is None or not row["active"] or row["role"] not in ("admin","dispatcher"):
        raise HTTPException(403,"Dispatch requires an active dispatcher or administrator")
    return owner


def _find(db,owner,dispatch_id):
    row = db.execute("SELECT * FROM dispatches WHERE organization_id=? AND id=?",
                     (owner,dispatch_id)).fetchone()
    if row is None:
        raise HTTPException(404,"Dispatch not found")
    return row


def list_releases(actor,limit=50,offset=0):
    owner = _tenant(actor)
    with storage.connect() as db:
        rows = db.execute("SELECT "+",".join(SUMMARY)+" FROM dispatches WHERE organization_id=? "
                          "ORDER BY delivery_date DESC,created_at DESC,id DESC LIMIT ? OFFSET ?",
                          (owner,limit,offset)).fetchall()
        return [_summary(row) for row in rows]


def get_release(actor,dispatch_id):
    owner = _tenant(actor)
    with storage.connect() as db:
        return _detail(_find(db,owner,dispatch_id))


def _number(value):
    return type(value) in (int,float) and math.isfinite(value) and value >= 0


def _eligible(request,result,reviewed):
    """Conservative structural checks on server-produced, persisted results.

    Does not recalculate matrices, prove legal compliance or verify road
    conditions. Old/incomplete snapshots fail closed rather than infer defaults.
    """
    def deny():
        raise HTTPException(409,"Stored result is not eligible for dispatch")
    if (result.get("feasible") is not True or result.get("served_routes_feasible") is not True
        or result.get("matrix_source") != "osrm" or result.get("geometry_source") != "osrm"
        or result.get("unassigned_orders_count") != 0 or result.get("unassigned_orders") != []
        or result.get("served_orders_count") != len(request.orders)):
        deny()
    warnings = result.get("warnings")
    if warnings != [] and not (warnings == [BREAK_REVIEW_ADVISORY] and reviewed is True):
        deny()
    orders = {o.id:o for o in request.orders}
    vehicles = {v.id:v for v in request.vehicles}
    seen,used = set(),set()
    routes = result.get("routes")
    if not isinstance(routes,list) or not routes:
        deny()
    has_breaks = False
    for route in routes:
        if not isinstance(route,dict):
            deny()
        vehicle_id = route.get("vehicle_id")
        vehicle = vehicles.get(vehicle_id)
        ids = route.get("stop_ids")
        stops = route.get("stops_detail")
        if (vehicle is None or vehicle_id in used or route.get("dispatchable") is not True
            or route.get("geometry_source") != "osrm" or route.get("break_events_truncated") is not False
            or not isinstance(ids,list) or not ids or not isinstance(stops,list)
            or len(stops)!=len(ids) or not route.get("geometry")):
            deny()
        used.add(vehicle_id)
        load,shift,km = (route.get(k) for k in ("total_load","total_duration_seconds","total_distance_km"))
        if not all(_number(v) for v in (load,shift,km)):
            deny()
        if load > vehicle.capacity+1e-6 or (vehicle.max_shift_seconds is not None and shift>vehicle.max_shift_seconds+1e-6):
            deny()
        start,end = route.get("depot_departure_seconds"),route.get("depot_return_seconds")
        if (not _number(start) or not _number(end) or abs(end-start-shift)>1e-5
            or start<request.solver_config.earliest_departure_seconds-1e-6
            or start>request.solver_config.latest_departure_seconds+1e-6):
            deny()
        breaks = route.get("break_events")
        pause = route.get("break_seconds")
        if not isinstance(breaks,list) or not _number(pause):
            deny()
        if bool(breaks) != (pause>1e-6):
            deny()
        has_breaks |= bool(breaks)
        previous=start
        expected_load=0.0
        for sequence,(oid,stop) in enumerate(zip(ids,stops),1):
            if not isinstance(oid,str) or oid not in orders or oid in seen or not isinstance(stop,dict):
                deny()
            order=orders[oid]
            seen.add(oid)
            expected_load+=order.demand
            if (stop.get("id")!=oid or stop.get("sequence")!=sequence
                or stop.get("lat")!=order.lat or stop.get("lon")!=order.lon
                or stop.get("demand")!=order.demand or stop.get("service_seconds")!=order.service_seconds):
                deny()
            arrival,depart,late=(stop.get(k) for k in ("arrival_seconds","departure_seconds","late_seconds"))
            if (not all(_number(x) for x in (arrival,depart,late)) or late>1e-6
                or arrival<previous-1e-6 or depart<arrival-1e-6 or depart>end+1e-6
                or (order.earliest_seconds is not None and stop.get("earliest_seconds")!=order.earliest_seconds)
                or (order.latest_seconds is not None and arrival>order.latest_seconds+1e-6)):
                deny()
            previous=depart
        if abs(load-expected_load)>1e-6:
            deny()
    if seen!=set(orders) or has_breaks!=(warnings==[BREAK_REVIEW_ADVISORY]):
        deny()


def _source_snapshot(db,owner,body):
    saved=planning._find(db,body.scenario_id,owner)
    if saved["revision"]!=body.scenario_revision:
        raise HTTPException(409,"Saved plan changed; reload and recalculate")
    run=db.execute("SELECT * FROM optimization_runs WHERE organization_id=? AND id=?",
                   (owner,body.source_run_id)).fetchone()
    if run is None:
        raise HTTPException(404,"Optimization run not found")
    try:
        current=OptimizationRequest.model_validate(planning._detail(saved)["scenario"])
        original=OptimizationRequest.model_validate(json.loads(run["request_json"]))
        result=json.loads(run["response_json"])
    except (ValidationError,ValueError,TypeError):
        raise HTTPException(409,"Saved plan or stored result is invalid") from None
    if current.model_dump(mode="json")!=original.model_dump(mode="json"):
        raise HTTPException(409,"Stored optimization does not match saved plan; recalculate")
    if not isinstance(result,dict) or not run["feasible"]:
        raise HTTPException(409,"Stored result is not eligible for dispatch")
    _eligible(original,result,True)
    return {"request":original.model_dump(mode="json"),"response":result,
            "source_run_created_at":run["created_at"],"schema_version":1}


def preview(actor,body):
    # Read-only, advisory preview. Release repeats every check under write locks.
    owner=_tenant(actor)
    if actor.role not in ("admin","dispatcher"):
        raise HTTPException(403,"Dispatch requires a dispatcher or administrator")
    with storage.connect() as db:
        snapshot=_source_snapshot(db,owner,body)
        return {"scenario_id":body.scenario_id,"scenario_revision":body.scenario_revision,
                "source_run_id":body.source_run_id,"snapshot":snapshot,
                "break_review_required":snapshot["response"]["warnings"]==[BREAK_REVIEW_ADVISORY]}


def preview_bookings(actor,body):
    owner=_tenant(actor)
    with storage.connect() as db:
        # Acquire locks in the same order as release, without writing records.
        planning._lock(db)
        _writer(db,actor)
        snapshot=_source_snapshot(db,owner,body)
        day=body.delivery_date.isoformat()
        return {"delivery_date":day,"allocations":booking_allocations.candidates(db,owner,snapshot,day)}


def release(actor,body):
    owner = _tenant(actor)
    command=body.model_dump(mode="json")
    key=command.pop("request_key")
    # Preserve pre-migration request fingerprints for legacy releases.
    if not command["booking_allocations"]:
        command.pop("booking_allocations")
    else:
        command["booking_allocations"].sort(key=lambda item:(item["order_id"],item["booking_revision"]))
    fingerprint=hashlib.sha256(_json(command).encode()).hexdigest()
    with storage.connect() as db:
        # Same planning lock as writes, then tenant lock. SQLite BEGIN IMMEDIATE
        # serializes both. Never acquire these locks in reverse order.
        planning._lock(db)
        _writer(db,actor)
        existing=db.execute("SELECT * FROM dispatches WHERE organization_id=? AND request_key=?",
                            (owner,key)).fetchone()
        if existing is not None:
            if existing["request_hash"]!=fingerprint:
                raise HTTPException(409,"Release request key was used with different inputs")
            return _detail(existing)
        snapshot=_source_snapshot(db,owner,body)
        result=snapshot['response']
        if result['warnings']==[BREAK_REVIEW_ADVISORY] and not body.break_reviewed:
            raise HTTPException(409,"Break review confirmation required")
        if db.execute("SELECT id FROM dispatches WHERE organization_id=? AND delivery_date=? AND status='released'",
                      (owner,body.delivery_date.isoformat())).fetchone():
            raise HTTPException(409,"An active dispatch already exists for this delivery date")
        count=db.execute("SELECT COUNT(*) AS n FROM dispatches WHERE organization_id=?",(owner,)).fetchone()["n"]
        if count>=MAX_RELEASES:
            raise HTTPException(409,"Dispatch retention limit reached; contact operator")
        links=booking_allocations.validate(db,owner,snapshot,body.delivery_date.isoformat(),body.booking_allocations)
        if links:
            snapshot["booking_allocations"]=links
        dispatch_id=uuid4().hex
        db.execute("""INSERT INTO dispatches(id,organization_id,source_run_id,scenario_id,scenario_revision,
                      delivery_date,shift_start,status,revision,approved_by,created_at,break_reviewed,
                      request_key,request_hash,snapshot_json)
                      VALUES (?,?,?,?,?,?,?,'released',1,?,?,?,?,?,?)""",
                   (dispatch_id,owner,body.source_run_id,body.scenario_id,body.scenario_revision,
                    body.delivery_date.isoformat(),body.shift_start,actor.account_id,_now(),
                    int(result["warnings"]==[BREAK_REVIEW_ADVISORY]),key,fingerprint,_json(snapshot)))
        booking_allocations.insert(db,owner,dispatch_id,links,_now())
        return _detail(_find(db,owner,dispatch_id))


def cancel(actor,dispatch_id,revision):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=_writer(db,actor)
        row=_find(db,owner,dispatch_id)
        if row["revision"]!=revision or row["status"]!="released":
            raise HTTPException(409,"Dispatch changed; reload before cancelling")
        now=_now()
        db.execute("""UPDATE dispatches SET status='cancelled',revision=revision+1,
                      cancelled_at=?,cancelled_by=? WHERE organization_id=? AND id=? AND revision=?""",
                   (now,actor.account_id,owner,dispatch_id,revision))
        booking_outcomes.record_cancellation(db,owner,dispatch_id,now)
        return _detail(_find(db,owner,dispatch_id))
