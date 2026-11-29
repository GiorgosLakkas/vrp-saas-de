"""Tenant-scoped reusable delivery locations. Existing plan snapshots are immutable."""
from uuid import uuid4

from fastapi import HTTPException

from app.services import dispatch, drivers, lifecycle, storage

MAX_CUSTOMERS = 1000
FIELDS = ("code","name","address","lat","lon","service_seconds")
PUBLIC = ("id",*FIELDS,"revision","created_at","updated_at")


def _public(row):
    return {key:row[key] for key in PUBLIC}


def _find(db,owner,customer_id):
    row=db.execute("SELECT * FROM customers WHERE organization_id=? AND id=?",
                   (owner,customer_id)).fetchone()
    if row is None:
        raise HTTPException(404,"Customer not found")
    return row


def list_customers(actor):
    owner=dispatch._tenant(actor)
    with storage.connect() as db:
        drivers._read_transaction(db)
        lifecycle.organization(db,owner,require_active=True)
        account=db.execute("SELECT active FROM accounts WHERE organization_id=? AND id=?",
                           (owner,actor.account_id)).fetchone()
        if account is None or not account["active"]:
            raise HTTPException(403,"Active company account required")
        rows=db.execute("SELECT * FROM customers WHERE organization_id=? ORDER BY code,id",
                        (owner,)).fetchall()
        return [_public(row) for row in rows]


def _unique(db,owner,code,exclude=""):
    if db.execute("SELECT id FROM customers WHERE organization_id=? AND code=? AND id<>?",
                  (owner,code,exclude)).fetchone():
        raise HTTPException(409,"Customer code already exists")


def create(actor,body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        count=db.execute("SELECT COUNT(*) AS n FROM customers WHERE organization_id=?",
                         (owner,)).fetchone()["n"]
        if count>=MAX_CUSTOMERS:
            raise HTTPException(409,"Customer directory limit reached")
        _unique(db,owner,body.code)
        customer_id,now=uuid4().hex,dispatch._now()
        db.execute("""INSERT INTO customers(id,organization_id,code,name,address,lat,lon,
                      service_seconds,revision,created_at,updated_at)
                      VALUES (?,?,?,?,?,?,?,?,1,?,?)""",
                   (customer_id,owner,*(getattr(body,key) for key in FIELDS),now,now))
        return _public(_find(db,owner,customer_id))


def update(actor,customer_id,body):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        row=_find(db,owner,customer_id)
        if row["revision"]!=body.revision:
            raise HTTPException(409,"Customer changed; refresh before editing")
        _unique(db,owner,body.code,customer_id)
        db.execute("""UPDATE customers SET code=?,name=?,address=?,lat=?,lon=?,
                      service_seconds=?,revision=revision+1,updated_at=?
                      WHERE organization_id=? AND id=? AND revision=?""",
                   (*(getattr(body,key) for key in FIELDS),dispatch._now(),
                    owner,customer_id,body.revision))
        return _public(_find(db,owner,customer_id))


def delete(actor,customer_id,revision):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        owner=dispatch._writer(db,actor)
        row=_find(db,owner,customer_id)
        if row["revision"]!=revision:
            raise HTTPException(409,"Customer changed; refresh before deleting")
        db.execute("DELETE FROM customers WHERE organization_id=? AND id=? AND revision=?",
                   (owner,customer_id,revision))
