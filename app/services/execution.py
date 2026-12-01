"""Append-only driver reports, distinct from immutable route plans.

A stop's state belongs to the released vehicle route, not to its current
assignment. Events retain the reporting assignment for attribution.
"""
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException

from app.services import dispatch, drivers, lifecycle, storage, execution_timing, exception_review, location_share, notification_drafts, booking_outcomes

STATUSES=("pending","arrived","delivered","failed","skipped")
TERMINAL=frozenset(("delivered","failed","skipped"))
EVENT_COLUMNS=("id","dispatch_id","assignment_id","vehicle_id","stop_sequence",
               "order_id","version","status","reason","recorded_at")


def _event(row):
    return {key:row[key] for key in EVENT_COLUMNS}


def _assignment(db,driver,assignment_id):
    owner=driver["organization_id"]
    row=db.execute(drivers._active_query()+" AND a.id=?",
                   (owner,driver["id"],assignment_id)).fetchone()
    if row is None:
        raise HTTPException(404,"Assigned route not found")
    release=dispatch._find(db,owner,row["dispatch_id"])
    route=next((r for r in json.loads(release["snapshot_json"])["response"]["routes"]
                if r["vehicle_id"]==row["vehicle_id"]),None)
    if route is None:
        raise HTTPException(404,"Assigned route not found")
    return row,route


def _events(db,owner,dispatch_id,vehicle_id=None):
    sql="SELECT * FROM delivery_events WHERE organization_id=? AND dispatch_id=?"
    params=[owner,dispatch_id]
    if vehicle_id is not None:
        sql+=" AND vehicle_id=?"
        params.append(vehicle_id)
    return [_event(row) for row in db.execute(
        sql+" ORDER BY vehicle_id,stop_sequence,version",tuple(params)).fetchall()]


def _progress(route,events):
    latest={event["stop_sequence"]:event for event in events}
    counts={status:0 for status in STATUSES}
    stops=[]
    for sequence,order_id in enumerate(route["stop_ids"],1):
        event=latest.get(sequence)
        state=event["status"] if event else "pending"
        counts[state]+=1
        stops.append({"sequence":sequence,"order_id":order_id,"status":state,
                      "version":event["version"] if event else 0,
                      "reason":event["reason"] if event else None,
                      "recorded_at":event["recorded_at"] if event else None})
    terminal=sum(counts[state] for state in TERMINAL)
    return {"vehicle_id":route["vehicle_id"],"total":len(stops),"counts":counts,
            "resolved":terminal,"all_resolved":bool(stops) and terminal==len(stops),
            "stops":stops}


HANDOFF_METHODS=frozenset(("recipient_handoff","reception_desk","authorized_dropoff"))


def _attestations(db,owner,dispatch_id,vehicle_id=None):
    sql="""SELECT a.event_id,a.method,e.stop_sequence
           FROM delivery_attestations a JOIN delivery_events e
             ON a.organization_id=e.organization_id AND a.event_id=e.id
           WHERE a.organization_id=? AND e.dispatch_id=? AND e.status='delivered'"""
    params=[owner,dispatch_id]
    if vehicle_id is not None:
        sql+=" AND e.vehicle_id=?"
        params.append(vehicle_id)
    return [dict(row) for row in db.execute(sql+" ORDER BY e.vehicle_id,e.stop_sequence",
                                          tuple(params)).fetchall()]


def _handoff(db,owner,event_id):
    row=db.execute("SELECT method FROM delivery_attestations WHERE organization_id=? AND event_id=?",
                   (owner,event_id)).fetchone()
    return row["method"] if row is not None else None


def _reported_event(row,method):
    event=_event(row)
    if method is not None:
        event["handoff_method"]=method
    return event


def driver_progress(access,assignment_id,include_attestations=False):
    with storage.connect() as db:
        drivers._read_transaction(db)
        driver=drivers._access(db,access)
        assignment,route=_assignment(db,driver,assignment_id)
        events=_events(db,driver["organization_id"],assignment["dispatch_id"],assignment["vehicle_id"])
        # Current stop states only, without earlier drivers' assignment identifiers.
        progress=_progress(route,events)
        if include_attestations:
            methods={a["stop_sequence"]:a["method"] for a in _attestations(
                db,driver["organization_id"],assignment["dispatch_id"],assignment["vehicle_id"])}
            for stop in progress["stops"]:
                stop["handoff_method"]=methods.get(stop["sequence"])
        return {"assignment_id":assignment_id,"dispatch_id":assignment["dispatch_id"],**progress}


def report(access,assignment_id,body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        driver=drivers._access(db,access)
        owner=driver["organization_id"]
        # Serialize with assignments, credential rotation, suspension and
        # cancellation. Revalidate after acquiring the organization lock.
        lifecycle.organization(db,owner,lock=True,require_active=True)
        driver=drivers._access(db,access)
        assignment,route=_assignment(db,driver,assignment_id)
        method=body.handoff_method
        if method is not None and (body.status!="delivered" or method not in HANDOFF_METHODS):
            raise HTTPException(422,"Invalid delivery handoff attestation")
        sequence=body.stop_sequence
        if not 1<=sequence<=len(route["stop_ids"]):
            raise HTTPException(404,"Stop not found")
        order_id=route["stop_ids"][sequence-1]
        existing=db.execute("""SELECT * FROM delivery_events WHERE organization_id=?
                               AND assignment_id=? AND request_key=?""",
                            (owner,assignment_id,body.request_key)).fetchone()
        if existing is not None:
            if (existing["stop_sequence"]!=sequence or existing["status"]!=body.status
                or existing["reason"]!=body.reason or existing["version"]!=body.expected_version+1
                or _handoff(db,owner,existing["id"])!=method):
                raise HTTPException(409,"Event request key was used with different inputs")
            return _reported_event(existing,method)
        latest=db.execute("""SELECT * FROM delivery_events WHERE organization_id=? AND dispatch_id=?
                             AND vehicle_id=? AND stop_sequence=? ORDER BY version DESC LIMIT 1""",
                          (owner,assignment["dispatch_id"],assignment["vehicle_id"],sequence)).fetchone()
        version=latest["version"] if latest else 0
        state=latest["status"] if latest else "pending"
        if version!=body.expected_version:
            raise HTTPException(409,"Stop changed; refresh before reporting")
        if state in TERMINAL or (state=="arrived" and body.status=="arrived"):
            raise HTTPException(409,"Delivery status transition not allowed")
        event_id=uuid4().hex
        db.execute("""INSERT INTO delivery_events(id,organization_id,dispatch_id,assignment_id,
                      vehicle_id,stop_sequence,order_id,version,status,reason,recorded_at,request_key)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (event_id,owner,assignment["dispatch_id"],assignment_id,assignment["vehicle_id"],
                    sequence,order_id,version+1,body.status,body.reason,dispatch._now(),body.request_key))
        if method is not None:
            db.execute("INSERT INTO delivery_attestations(event_id,organization_id,method) VALUES (?,?,?)",
                       (event_id,owner,method))
        event=db.execute("SELECT * FROM delivery_events WHERE id=? AND organization_id=?",
                         (event_id,owner)).fetchone()
        booking_outcomes.record_terminal(db,owner,event,method)
        return _reported_event(event,method)


def company_progress(actor,dispatch_id,include_timing=False,include_decisions=False,include_locations=False,include_attestations=False,include_notifications=False):
    owner=dispatch._tenant(actor)
    with storage.connect() as db:
        drivers._read_transaction(db)
        release=dispatch._find(db,owner,dispatch_id)
        snapshot=json.loads(release["snapshot_json"])
        routes=snapshot["response"]["routes"]
        events=_events(db,owner,dispatch_id)
        by_vehicle={}
        for event in events:
            by_vehicle.setdefault(event["vehicle_id"],[]).append(event)
        progress=[_progress(route,by_vehicle.get(route["vehicle_id"],[])) for route in routes]
        if include_timing:
            now=datetime.now(timezone.utc)
            orders={order["id"]:order for order in snapshot["request"]["orders"]}
            for route, item in zip(routes,progress):
                item["timing"]=execution_timing.route_timing(release,route,item,orders,now)
        counts={status:sum(route["counts"][status] for route in progress) for status in STATUSES}
        total=sum(counts.values())
        resolved=sum(counts[state] for state in TERMINAL)
        decisions={"exception_decisions":exception_review.list_decisions(db,owner,dispatch_id)} if include_decisions else {}
        positions=location_share.company_positions(db,actor,release) if include_locations else {}
        attestations={"delivery_attestations":_attestations(db,owner,dispatch_id)} if include_attestations else {}
        notifications={"notification_drafts":notification_drafts.list_drafts(db,owner,dispatch_id)} if include_notifications else {}
        return {"dispatch_id":dispatch_id,"dispatch_status":release["status"],
                "total":total,"counts":counts,"resolved":resolved,
                "all_resolved":bool(total) and resolved==total,"routes":progress,
                "events":events,**decisions,**positions,**attestations,**notifications}
