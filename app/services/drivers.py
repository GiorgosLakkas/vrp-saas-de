"""Separate, least-privilege driver credentials and immutable route assignments.

Company-account tokens and driver tokens are deliberately incompatible.
No driver secret is stored in plaintext or exposed in lists/exports.
"""
import json
import secrets
import time
from uuid import uuid4
from dataclasses import dataclass

from fastapi import HTTPException, Request

from app.services import auth, dispatch, lifecycle, storage
from app.services.security import enforce_actor

SESSION_COOKIE='routepilot_driver_session'
SESSION_PATH='/api/v1/driver'
SESSION_SECONDS=8*3600
MAX_SESSIONS=5
MAX_DRIVERS=100
MAX_ASSIGNMENTS_PER_RELEASE=300
DRIVER_COLUMNS=("id","name","active","created_at","created_by",
                "credential_expires_at","credential_issued_at")
ASSIGNMENT_COLUMNS=("id","dispatch_id","driver_id","vehicle_id","assigned_at",
                    "assigned_by","revoked_at","revoked_by")


def _manager(actor,admin=False):
    owner=dispatch._tenant(actor)
    if actor.role not in (("admin",) if admin else ("admin","dispatcher")):
        raise HTTPException(403,"Driver management access denied")
    return owner


def _write(db,actor,admin=False):
    _manager(actor,admin)
    lifecycle.begin_write(db)
    owner=dispatch._writer(db,actor)
    if admin:
        row=db.execute("SELECT role FROM accounts WHERE organization_id=? AND id=?",
                       (owner,actor.account_id)).fetchone()
        if row["role"]!="admin":
            raise HTTPException(403,"Administrator required")
    return owner


def _driver(db,owner,driver_id):
    row=db.execute("SELECT * FROM drivers WHERE organization_id=? AND id=?",
                   (owner,driver_id)).fetchone()
    if row is None:
        raise HTTPException(404,"Driver not found")
    return row


def _public_driver(row):
    out={key:row[key] for key in DRIVER_COLUMNS}
    out["active"]=bool(out["active"])
    out["credential_active"]=bool(row["active"] and row["credential_digest"]
                                  and row["credential_expires_at"]>int(time.time()))
    return out


def list_drivers(actor):
    owner=_manager(actor)
    with storage.connect() as db:
        return [_public_driver(row) for row in db.execute(
            "SELECT * FROM drivers WHERE organization_id=? ORDER BY name,id",(owner,)).fetchall()]


def create_driver(actor,name):
    name=name.strip()
    if not name or len(name)>120 or any(ord(c)<32 or ord(c)==127 for c in name):
        raise HTTPException(422,"Invalid driver name")
    with storage.connect() as db:
        owner=_write(db,actor,admin=True)
        if db.execute("SELECT COUNT(*) AS n FROM drivers WHERE organization_id=?",(owner,)).fetchone()["n"]>=MAX_DRIVERS:
            raise HTTPException(409,"Driver directory limit reached")
        driver_id=uuid4().hex
        db.execute("INSERT INTO drivers(id,organization_id,name,active,created_at,created_by) VALUES (?,?,?,1,?,?)",
                   (driver_id,owner,name,dispatch._now(),actor.account_id))
        return _public_driver(_driver(db,owner,driver_id))


def issue_credential(actor,driver_id,days):
    if not 1<=days<=30:
        raise HTTPException(422,"Credential lifetime must be 1 to 30 days")
    with storage.connect() as db:
        owner=_write(db,actor,admin=True)
        row=_driver(db,owner,driver_id)
        if not row["active"]:
            raise HTTPException(409,"Driver is disabled")
        db.execute("DELETE FROM driver_sessions WHERE organization_id=? AND driver_id=?",(owner,driver_id))
        token="rd_"+secrets.token_urlsafe(32)
        db.execute("""UPDATE drivers SET credential_digest=?,credential_expires_at=?,
                      credential_issued_at=? WHERE organization_id=? AND id=?""",
                   (auth.digest(token),int(time.time())+days*86400,dispatch._now(),owner,driver_id))
        return {"driver":_public_driver(_driver(db,owner,driver_id)),"token":token}


def revoke_credential(actor,driver_id,disable=False):
    with storage.connect() as db:
        owner=_write(db,actor,admin=True)
        _driver(db,owner,driver_id)
        db.execute("DELETE FROM driver_sessions WHERE organization_id=? AND driver_id=?",(owner,driver_id))
        db.execute("""UPDATE drivers SET credential_digest=NULL,credential_expires_at=NULL,
                      active=CASE WHEN ?=1 THEN 0 ELSE active END
                      WHERE organization_id=? AND id=?""",(int(disable),owner,driver_id))
        return _public_driver(_driver(db,owner,driver_id))


def _assignment(row):
    return {key:row[key] for key in ASSIGNMENT_COLUMNS}


def list_assignments(actor,dispatch_id):
    owner=_manager(actor)
    with storage.connect() as db:
        dispatch._find(db,owner,dispatch_id)
        return [_assignment(row) for row in db.execute(
            """SELECT * FROM driver_assignments WHERE organization_id=? AND dispatch_id=?
               ORDER BY assigned_at,id""",(owner,dispatch_id)).fetchall()]


def assign(actor,dispatch_id,vehicle_id,driver_id,revision):
    with storage.connect() as db:
        owner=_write(db,actor)
        release=dispatch._find(db,owner,dispatch_id)
        if release["status"]!="released" or release["revision"]!=revision:
            raise HTTPException(409,"Dispatch changed or is cancelled")
        if not _driver(db,owner,driver_id)["active"]:
            raise HTTPException(409,"Driver is disabled")
        routes=json.loads(release["snapshot_json"])["response"]["routes"]
        if not any(r["vehicle_id"]==vehicle_id and r["dispatchable"] is True for r in routes):
            raise HTTPException(404,"Vehicle route not found")
        rows=db.execute("""SELECT * FROM driver_assignments WHERE organization_id=? AND dispatch_id=?
                           AND revoked_at IS NULL AND (driver_id=? OR vehicle_id=?)""",
                        (owner,dispatch_id,driver_id,vehicle_id)).fetchall()
        if rows:
            if len(rows)==1 and rows[0]["driver_id"]==driver_id and rows[0]["vehicle_id"]==vehicle_id:
                return _assignment(rows[0])
            raise HTTPException(409,"Driver or vehicle already assigned; revoke first")
        count=db.execute("SELECT COUNT(*) AS n FROM driver_assignments WHERE organization_id=? AND dispatch_id=?",
                         (owner,dispatch_id)).fetchone()["n"]
        if count>=MAX_ASSIGNMENTS_PER_RELEASE:
            raise HTTPException(409,"Assignment history limit reached")
        assignment_id=uuid4().hex
        db.execute("""INSERT INTO driver_assignments(id,organization_id,dispatch_id,driver_id,vehicle_id,
                      assigned_at,assigned_by) VALUES (?,?,?,?,?,?,?)""",
                   (assignment_id,owner,dispatch_id,driver_id,vehicle_id,dispatch._now(),actor.account_id))
        return _assignment(db.execute("SELECT * FROM driver_assignments WHERE id=?",(assignment_id,)).fetchone())


def unassign(actor,dispatch_id,assignment_id):
    with storage.connect() as db:
        owner=_write(db,actor)
        dispatch._find(db,owner,dispatch_id)
        row=db.execute("SELECT * FROM driver_assignments WHERE organization_id=? AND dispatch_id=? AND id=?",
                       (owner,dispatch_id,assignment_id)).fetchone()
        if row is None:
            raise HTTPException(404,"Assignment not found")
        if row["revoked_at"] is None:
            db.execute("UPDATE driver_assignments SET revoked_at=?,revoked_by=? WHERE id=?",
                       (dispatch._now(),actor.account_id,assignment_id))
        return _assignment(db.execute("SELECT * FROM driver_assignments WHERE id=?",(assignment_id,)).fetchone())


def _credential(db,token_digest):
    row=db.execute("""SELECT d.id,d.name,d.organization_id,d.credential_expires_at FROM drivers d
                      JOIN organizations o ON o.id=d.organization_id
                      WHERE d.credential_digest=? AND d.credential_expires_at>?
                      AND d.active=1 AND o.active=1""",(token_digest,int(time.time()))).fetchone()
    if row is None:
        raise HTTPException(401,"Driver authentication required",headers={"WWW-Authenticate":"Bearer"})
    return row


@dataclass(frozen=True)
class SessionAccess:
    digest: str


def _valid_token(token,prefix):
    return token.startswith(prefix) and len(token)==46 and token.isascii()


def _session_actor(db,digest):
    now=int(time.time())
    row=db.execute("""SELECT d.id,d.name,d.organization_id FROM driver_sessions s
                      JOIN drivers d ON d.id=s.driver_id AND d.organization_id=s.organization_id
                      JOIN organizations o ON o.id=d.organization_id
                      WHERE s.token_digest=? AND s.expires_at>? AND d.credential_expires_at>?
                      AND d.credential_digest=s.credential_digest AND d.active=1 AND o.active=1""",
                   (digest,now,now)).fetchone()
    if row is None:
        raise HTTPException(401,"Driver authentication required",headers={"WWW-Authenticate":"Bearer"})
    return row


def _access(db,access):
    return _session_actor(db,access.digest) if isinstance(access,SessionAccess) else _credential(db,access)


def create_session(token,previous=""):
    if not _valid_token(token,"rd_"):
        raise HTTPException(401,"Driver authentication required")
    digest=auth.digest(token)
    with storage.connect() as db:
        lifecycle.begin_write(db)
        row=_credential(db,digest)
        lifecycle.organization(db,row["organization_id"],lock=True,require_active=True)
        row=_credential(db,digest)
        now=int(time.time())
        owner,driver_id=row["organization_id"],row["id"]
        # Only remove this driver's previous session under the same tenant lock.
        if _valid_token(previous,"ds_"):
            db.execute("DELETE FROM driver_sessions WHERE token_digest=? AND organization_id=? AND driver_id=?",
                       (auth.digest(previous),owner,driver_id))
        db.execute("DELETE FROM driver_sessions WHERE organization_id=? AND expires_at<=?",(owner,now))
        count=db.execute("SELECT COUNT(*) AS n FROM driver_sessions WHERE organization_id=? AND driver_id=?",
                         (owner,driver_id)).fetchone()["n"]
        if count>=MAX_SESSIONS:
            raise HTTPException(429,"Driver session limit reached",headers={"Retry-After":"60"})
        session="ds_"+secrets.token_urlsafe(32)
        expires=min(row["credential_expires_at"],now+SESSION_SECONDS)
        db.execute("""INSERT INTO driver_sessions(token_digest,organization_id,driver_id,credential_digest,expires_at)
                      VALUES (?,?,?,?,?)""",(auth.digest(session),owner,driver_id,digest,expires))
        return session,expires-now


def end_session(token):
    if _valid_token(token,"ds_"):
        with storage.connect() as db:
            db.execute("DELETE FROM driver_sessions WHERE token_digest=?",(auth.digest(token),))


def driver_token(request:Request):
    if not auth.enabled():
        raise HTTPException(401,"Driver authentication required",headers={"WWW-Authenticate":"Bearer"})
    authorization=request.headers.get("Authorization")
    if authorization is not None:
        scheme,_,token=authorization.partition(" ")
        if scheme.lower()!="bearer" or not _valid_token(token,"rd_"):
            raise HTTPException(401,"Driver authentication required",headers={"WWW-Authenticate":"Bearer"})
        access=auth.digest(token)
    else:
        token=request.cookies.get(SESSION_COOKIE,"")
        if not _valid_token(token,"ds_"):
            raise HTTPException(401,"Driver authentication required",headers={"WWW-Authenticate":"Bearer"})
        if request.method not in ("GET","HEAD","OPTIONS"):
            auth.require_origin(request)
        access=SessionAccess(auth.digest(token))
    with storage.connect() as db:
        row=_access(db,access)
    enforce_actor(request,auth.Principal(row["organization_id"],row["id"],"driver"))
    return access


def _read_transaction(db):
    if db.postgres:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    else:
        db.execute("BEGIN")


def _active_query():
    return """SELECT a.id,a.dispatch_id,a.vehicle_id,d.delivery_date,d.shift_start
              FROM driver_assignments a JOIN dispatches d
              ON d.id=a.dispatch_id AND d.organization_id=a.organization_id
              WHERE a.organization_id=? AND a.driver_id=? AND a.revoked_at IS NULL
              AND d.status='released'"""


def driver_routes(digest,limit=50,offset=0,delivery_date=None):
    with storage.connect() as db:
        _read_transaction(db)
        driver=_access(db,digest)
        predicate=_active_query()
        params=[driver["organization_id"],driver["id"]]
        if delivery_date is not None:
            predicate+=" AND d.delivery_date=?"
            params.append(delivery_date.isoformat())
        rows=db.execute(predicate+" ORDER BY d.delivery_date DESC,a.id LIMIT ? OFFSET ?",
                        (*params,limit,offset)).fetchall()
        return {"driver":{"id":driver["id"],"name":driver["name"]},
                "assignments":[dict(row) for row in rows]}


def driver_route(digest,assignment_id):
    with storage.connect() as db:
        _read_transaction(db)
        driver=_access(db,digest)
        row=db.execute(_active_query()+" AND a.id=?",
                       (driver["organization_id"],driver["id"],assignment_id)).fetchone()
        if row is None:
            raise HTTPException(404,"Assigned route not found")
        release=dispatch._find(db,driver["organization_id"],row["dispatch_id"])
        snapshot=json.loads(release["snapshot_json"])
        route=next((r for r in snapshot["response"]["routes"] if r["vehicle_id"]==row["vehicle_id"]),None)
        if route is None:
            raise HTTPException(404,"Assigned route not found")
        # Explicit allowlist: no complete request/response, other routes, fleet,
        # solver settings, tenant-wide history, costs or approval identity.
        route_keys=("vehicle_id","stop_ids","stops_detail","total_distance_km",
                    "total_duration_seconds","depot_departure_seconds","depot_return_seconds",
                    "break_events","break_seconds","navigation_urls")
        stop_keys=("id","sequence","lat","lon","demand","service_seconds","earliest_seconds",
                   "latest_seconds","arrival_seconds","start_service_seconds","departure_seconds")
        result={key:route[key] for key in route_keys}
        result["stops_detail"]=[{key:stop.get(key) for key in stop_keys} for stop in route["stops_detail"]]
        depot=snapshot["request"]["depot"]
        from app.services import location_share
        capability = {"location_sharing": True} if (
            isinstance(digest, SessionAccess)
            and location_share.enabled_for(driver["organization_id"])
            and row["delivery_date"] == location_share.operational_date()
        ) else {}
        return {**dict(row),**capability,"driver":{"id":driver["id"],"name":driver["name"]},
                "depot":{key:depot.get(key) for key in ("lat","lon","address")},
                "route":result}
