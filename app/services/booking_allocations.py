"""Explicit booking allocation validation under the release transaction.

Allocation fences outlive dispatch retention; no automatic freeing of a
possibly fulfilled booking. No inference of historical links.
"""
from fastapi import HTTPException

FIELDS=("lat","lon","demand","service_seconds","earliest_seconds","latest_seconds","priority")


def candidates(db,owner,snapshot,day):
    planned={order["id"]:order for order in snapshot["request"]["orders"]}
    if not planned:
        return []
    placeholders=",".join("?" for _ in planned)
    rows=db.execute(
        "SELECT * FROM delivery_orders WHERE organization_id=? AND reference IN ("+placeholders+") ORDER BY reference",
        (owner,*planned)).fetchall()
    stops={oid:(route["vehicle_id"],seq)
           for route in snapshot["response"]["routes"]
           for seq,oid in enumerate(route["stop_ids"],1)}
    result=[]
    for row in rows:
        if (row["status"]!="open" or row["delivery_date"]!=day
                or any(row[key]!=planned[row["reference"]][key] for key in FIELDS)):
            raise HTTPException(409,"Booking date, status or delivery fields do not match the saved plan")
        if db.execute("SELECT order_id FROM delivery_order_allocations WHERE organization_id=? AND order_id=?",
                      (owner,row["id"])).fetchone():
            raise HTTPException(409,"Booking has already been allocated; reconciliation required")
        vehicle,seq=stops[row["reference"]]
        result.append({"order_id":row["id"],"booking_revision":row["revision"],
                       "reference":row["reference"],"vehicle_id":vehicle,"stop_sequence":seq})
    return result


def validate(db,owner,snapshot,day,requested):
    expected=candidates(db,owner,snapshot,day)
    supplied=[(item.order_id,item.booking_revision) for item in requested]
    if len(set(supplied))!=len(supplied) or sorted(supplied)!=sorted(
            (item["order_id"],item["booking_revision"]) for item in expected):
        raise HTTPException(409,"Explicit current booking allocation review required")
    return expected


def insert(db,owner,dispatch_id,items,now):
    for item in items:
        db.execute("""INSERT INTO delivery_order_allocations
                      (order_id,organization_id,dispatch_id,booking_revision,reference,vehicle_id,stop_sequence,allocated_at)
                      VALUES (?,?,?,?,?,?,?,?)""",
                   (item["order_id"],owner,dispatch_id,item["booking_revision"],item["reference"],
                    item["vehicle_id"],item["stop_sequence"],now))


def require_unallocated(db,owner,order_id):
    if db.execute("SELECT order_id FROM delivery_order_allocations WHERE organization_id=? AND order_id=?",
                  (owner,order_id)).fetchone():
        raise HTTPException(409,"Allocated booking is locked until reconciliation")
