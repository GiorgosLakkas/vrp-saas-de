"""Durable facts from explicitly allocated stops; dispatcher follow-up is separate.

No inference from customer names, mutable order references or unreported stops.
These rows intentionally outlive dispatch retention.
"""
from fastapi import HTTPException


def record_terminal(db,owner,event,method):
    if event["status"] not in ("delivered","failed","skipped"):
        return
    link=db.execute("""SELECT order_id,reference FROM delivery_order_allocations
                        WHERE organization_id=? AND dispatch_id=? AND vehicle_id=? AND stop_sequence=?""",
                    (owner,event["dispatch_id"],event["vehicle_id"],event["stop_sequence"])).fetchone()
    if link is None:
        return
    if link["reference"]!=event["order_id"]:
        raise RuntimeError("Allocated stop identity mismatch")
    db.execute("""INSERT INTO delivery_order_outcomes
                  (order_id,organization_id,outcome,event_id,reason,handoff_method,recorded_at)
                  VALUES (?,?,?,?,?,?,?)""",
               (link["order_id"],owner,event["status"],event["id"],event["reason"],method,event["recorded_at"]))


def record_cancellation(db,owner,dispatch_id,now):
    # Same tenant lock as driver writes. No pending or arrived stop is
    # asserted to have failed or to be undelivered.
    db.execute("""INSERT INTO delivery_order_outcomes(order_id,organization_id,outcome,recorded_at)
                  SELECT a.order_id,a.organization_id,'cancelled_unresolved',?
                  FROM delivery_order_allocations a
                  WHERE a.organization_id=? AND a.dispatch_id=?
                    AND NOT EXISTS (SELECT 1 FROM delivery_order_outcomes o
                                    WHERE o.organization_id=a.organization_id AND o.order_id=a.order_id)""",
               (now,owner,dispatch_id))


FOLLOWUP_COLUMNS=("order_id","actor_id","action","retry_order_id","retry_reference","retry_date","recorded_at")


def followup_row(db,owner,order_id):
    return db.execute("SELECT * FROM delivery_order_followups WHERE organization_id=? AND order_id=?",
                      (owner,order_id)).fetchone()


def public_followup(row):
    return {key:row[key] for key in FOLLOWUP_COLUMNS}


def require_retry_deletable(db,owner,order_id):
    if db.execute("SELECT order_id FROM delivery_order_followups WHERE organization_id=? AND retry_order_id=?",
                  (owner,order_id)).fetchone():
        raise HTTPException(409,"Retry booking history must be retained; cancel rather than delete")


def decorate_ledger(db,owner,day,items):
    """Read in the existing consistent ledger transaction, scoped by tenant/date."""
    if not items:
        return items
    by_id={item["id"]:item for item in items}
    for row in db.execute("""SELECT r.order_id,r.outcome,r.event_id,r.reason,r.handoff_method,r.recorded_at
                             FROM delivery_order_outcomes r JOIN delivery_orders o
                               ON r.organization_id=o.organization_id AND r.order_id=o.id
                             WHERE r.organization_id=? AND o.delivery_date=?""",(owner,day)).fetchall():
        by_id[row["order_id"]]["outcome"]={k:row[k] for k in ("outcome","event_id","reason","handoff_method","recorded_at")}
    for row in db.execute("""SELECT f.* FROM delivery_order_followups f JOIN delivery_orders o
                               ON f.organization_id=o.organization_id AND f.order_id=o.id
                             WHERE f.organization_id=? AND o.delivery_date=?""",(owner,day)).fetchall():
        by_id[row["order_id"]]["followup"]=public_followup(row)
    for row in db.execute("""SELECT f.order_id,f.retry_order_id,p.reference FROM delivery_order_followups f
                             JOIN delivery_orders o ON f.organization_id=o.organization_id AND f.retry_order_id=o.id
                             JOIN delivery_orders p ON f.organization_id=p.organization_id AND f.order_id=p.id
                             WHERE f.organization_id=? AND o.delivery_date=?""",(owner,day)).fetchall():
        by_id[row["retry_order_id"]]["retry_of"]={"order_id":row["order_id"],"reference":row["reference"]}
    return items
