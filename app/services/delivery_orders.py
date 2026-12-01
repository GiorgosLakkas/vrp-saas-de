"""Dated order ledger; customer details are a booking-time snapshot."""
from uuid import uuid4

from fastapi import HTTPException

from app.services import customers, dispatch, drivers, lifecycle, storage, booking_allocations, booking_outcomes

MAX_ORDERS = 10000
MAX_PER_DATE = 250
PUBLIC=("id","reference","customer_id","customer_code","customer_name","customer_address",
        "lat","lon","delivery_date","demand","service_seconds","earliest_seconds",
        "latest_seconds","priority","status","revision","created_at","updated_at")


def _public(row):
    return {key:row[key] for key in PUBLIC}


def _find(db,owner,order_id):
    row=db.execute("SELECT * FROM delivery_orders WHERE organization_id=? AND id=?",
                   (owner,order_id)).fetchone()
    if row is None:
        raise HTTPException(404,"Delivery order not found")
    return row


def list_orders(actor,delivery_date):
    owner=dispatch._tenant(actor)
    with storage.connect() as db:
        drivers._read_transaction(db)
        lifecycle.organization(db,owner,require_active=True)
        account=db.execute("SELECT active FROM accounts WHERE organization_id=? AND id=?",
                           (owner,actor.account_id)).fetchone()
        if account is None or not account["active"]:
            raise HTTPException(403,"Active company account required")
        rows=db.execute("""SELECT * FROM delivery_orders WHERE organization_id=? AND delivery_date=?
                           ORDER BY reference,id""",(owner,delivery_date.isoformat())).fetchall()
        links={row["order_id"]:dict(row) for row in db.execute(
            """SELECT a.order_id,a.dispatch_id,a.vehicle_id,a.stop_sequence,a.booking_revision,
                      a.allocated_at,d.status AS dispatch_status
               FROM delivery_order_allocations a
               JOIN delivery_orders o ON o.organization_id=a.organization_id AND o.id=a.order_id
               LEFT JOIN dispatches d ON d.organization_id=a.organization_id AND d.id=a.dispatch_id
               WHERE a.organization_id=? AND o.delivery_date=?""",
            (owner,delivery_date.isoformat())).fetchall()}
        items=[dict(_public(row),allocation=links[row["id"]]) if row["id"] in links else _public(row)
               for row in rows]
        return booking_outcomes.decorate_ledger(db,owner,delivery_date.isoformat(),items)


def _date_limit(db,owner,day,exclude=""):
    count=db.execute("""SELECT COUNT(*) AS n FROM delivery_orders
                        WHERE organization_id=? AND delivery_date=? AND id<>?""",
                     (owner,day,exclude)).fetchone()["n"]
    if count>=MAX_PER_DATE:
        raise HTTPException(409,"Delivery date order limit reached")


def create(actor,body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        customer=customers._find(db,owner,body.customer_id)
        count=db.execute("SELECT COUNT(*) AS n FROM delivery_orders WHERE organization_id=?",
                         (owner,)).fetchone()["n"]
        if count>=MAX_ORDERS:
            raise HTTPException(409,"Delivery order directory limit reached")
        if db.execute("SELECT id FROM delivery_orders WHERE organization_id=? AND reference=?",
                      (owner,body.reference)).fetchone():
            raise HTTPException(409,"Delivery reference already exists")
        day=body.delivery_date.isoformat()
        _date_limit(db,owner,day)
        oid,now=uuid4().hex,dispatch._now()
        service=customer["service_seconds"] if body.service_seconds is None else body.service_seconds
        db.execute("""INSERT INTO delivery_orders
            (id,organization_id,reference,customer_id,customer_code,customer_name,customer_address,
             lat,lon,delivery_date,demand,service_seconds,earliest_seconds,latest_seconds,priority,
             status,revision,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',1,?,?)""",
            (oid,owner,body.reference,customer["id"],customer["code"],customer["name"],
             customer["address"],customer["lat"],customer["lon"],day,body.demand,service,
             body.earliest_seconds,body.latest_seconds,body.priority,now,now))
        return _public(_find(db,owner,oid))


def _current(db,owner,order_id,revision,status):
    row=_find(db,owner,order_id)
    booking_allocations.require_unallocated(db,owner,order_id)
    if row["revision"]!=revision or row["status"]!=status:
        raise HTTPException(409,"Delivery order changed or has incompatible status")
    return row


def update(actor,order_id,body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        row=_current(db,owner,order_id,body.revision,"open")
        day=body.delivery_date.isoformat()
        _date_limit(db,owner,day,order_id)
        service=row["service_seconds"] if body.service_seconds is None else body.service_seconds
        db.execute("""UPDATE delivery_orders SET delivery_date=?,demand=?,service_seconds=?,
                      earliest_seconds=?,latest_seconds=?,priority=?,revision=revision+1,updated_at=?
                      WHERE organization_id=? AND id=? AND revision=?""",
                   (day,body.demand,service,body.earliest_seconds,body.latest_seconds,
                    body.priority,dispatch._now(),owner,order_id,body.revision))
        return _public(_find(db,owner,order_id))


def cancel(actor,order_id,revision):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        _current(db,owner,order_id,revision,"open")
        db.execute("""UPDATE delivery_orders SET status='cancelled',revision=revision+1,updated_at=?
                      WHERE organization_id=? AND id=? AND revision=?""",
                   (dispatch._now(),owner,order_id,revision))
        return _public(_find(db,owner,order_id))


def delete(actor,order_id,revision):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        _current(db,owner,order_id,revision,"cancelled")
        booking_outcomes.require_retry_deletable(db,owner,order_id)
        db.execute("DELETE FROM delivery_orders WHERE organization_id=? AND id=? AND revision=?",
                   (owner,order_id,revision))


def followup(actor,order_id,body):
    """One explicit, immutable follow-up per unsuccessful or unresolved allocation."""
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        parent=_find(db,owner,order_id)
        day=body.delivery_date.isoformat() if body.delivery_date is not None else None
        existing=booking_outcomes.followup_row(db,owner,order_id)
        if existing is not None:
            if (existing["action"]!=body.action or existing["retry_reference"]!=body.reference
                    or existing["retry_date"]!=day):
                raise HTTPException(409,"A different follow-up is already recorded")
            return booking_outcomes.public_followup(existing)
        outcome=db.execute("SELECT outcome FROM delivery_order_outcomes WHERE organization_id=? AND order_id=?",
                           (owner,order_id)).fetchone()
        if outcome is None or outcome["outcome"] not in ("failed","skipped","cancelled_unresolved"):
            raise HTTPException(409,"An unsuccessful or unresolved allocated delivery is required")
        retry_id=None
        now=dispatch._now()
        if body.action=="retry_created":
            if day<=parent["delivery_date"]:
                raise HTTPException(409,"Retry date must be later than original delivery date")
            count=db.execute("SELECT COUNT(*) AS n FROM delivery_orders WHERE organization_id=?",
                             (owner,)).fetchone()["n"]
            if count>=MAX_ORDERS:
                raise HTTPException(409,"Delivery order directory limit reached")
            _date_limit(db,owner,day)
            if db.execute("SELECT id FROM delivery_orders WHERE organization_id=? AND reference=?",
                          (owner,body.reference)).fetchone():
                raise HTTPException(409,"Delivery reference already exists")
            retry_id=uuid4().hex
            # Copy the historical destination, even if the customer directory
            # entry was subsequently edited or removed. Review before dispatch.
            db.execute("""INSERT INTO delivery_orders
                (id,organization_id,reference,customer_id,customer_code,customer_name,customer_address,
                 lat,lon,delivery_date,demand,service_seconds,earliest_seconds,latest_seconds,priority,
                 status,revision,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',1,?,?)""",
                (retry_id,owner,body.reference,parent["customer_id"],parent["customer_code"],parent["customer_name"],
                 parent["customer_address"],parent["lat"],parent["lon"],day,parent["demand"],parent["service_seconds"],
                 parent["earliest_seconds"],parent["latest_seconds"],parent["priority"],now,now))
        db.execute("""INSERT INTO delivery_order_followups
            (order_id,organization_id,actor_id,action,retry_order_id,retry_reference,retry_date,recorded_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (order_id,owner,actor.account_id,body.action,retry_id,body.reference,day,now))
        return booking_outcomes.public_followup(booking_outcomes.followup_row(db,owner,order_id))
