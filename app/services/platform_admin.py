"""Privileged offline/host-side administration. Never mounted as an HTTP API.

The caller must already have trusted operator access to the configured database.
Operator labels are attribution hints, not independently authenticated identities.
"""
from __future__ import annotations

import argparse
import json
import time
from uuid import uuid4

from fastapi import HTTPException
from app.services import company, entitlements, lifecycle, storage
from app.services.auth import ROLES
from app.services.job_journal import WRITE_LOCK, _prune
from app.services.jobs import now

MAX_PAGE = 100


def _name(name):
    value=name.strip()
    if not value or len(value)>120 or any(ord(c)<32 for c in value):
        raise HTTPException(422,"Invalid name")
    return value


def _new_account(db, owner, name, role, days):
    if role not in ROLES:
        raise HTTPException(422,"Invalid account role")
    count=db.execute("SELECT COUNT(*) AS n FROM accounts WHERE organization_id=?",(owner,)).fetchone()["n"]
    if count>=company.MAX_MEMBERS:
        raise HTTPException(409,"Company member limit reached")
    account=uuid4().hex
    db.execute("INSERT INTO accounts(id,organization_id,name,role) VALUES (?,?,?,?)",
               (account,owner,_name(name),role))
    return {"account_id":account,**company._new_key(db,account,days)}


def onboard(name, admin_name, plan="pilot", days=7, *, operator_label):
    if plan not in entitlements.PLANS:
        raise HTTPException(422,"Unknown plan")
    owner=uuid4().hex
    with storage.connect() as db:
        lifecycle.begin_write(db)
        db.execute("INSERT INTO organizations(id,name,plan) VALUES (?,?,?)",
                   (owner,_name(name),plan))
        credentials=_new_account(db,owner,admin_name,"admin",days)
        lifecycle.audit(db,owner,operator_label,"company_created",detail=plan)
        lifecycle.audit(db,owner,operator_label,"account_created",credentials["account_id"],"admin")
        lifecycle.audit(db,owner,operator_label,"key_issued",credentials["key_id"])
        return {"organization_id":owner,"plan":plan,**credentials}


def list_companies(*, after="", limit=50):
    if not 1<=limit<=MAX_PAGE:
        raise ValueError("Limit must be 1 to 100")
    month=entitlements.period()
    with storage.connect() as db:
        rows=db.execute("""SELECT o.id,o.name,o.plan,o.active,
            COALESCE(u.optimization_attempts,0) AS optimization_attempts,
            COALESCE(u.evaluation_attempts,0) AS evaluation_attempts
            FROM organizations o LEFT JOIN monthly_compute_usage u
            ON o.id=u.organization_id AND u.period=?
            WHERE o.id>? ORDER BY o.id LIMIT ?""",(month,after,limit+1)).fetchall()
    return {"period":month,"companies":[dict(r,active=bool(r["active"])) for r in rows[:limit]],
            "next_after":rows[limit-1]["id"] if len(rows)>limit else None}


def detail(owner):
    with storage.connect() as db:
        org=dict(lifecycle.organization(db,owner))
        org["active"]=bool(org["active"])
        accounts=db.execute("""SELECT id,name,role,active FROM accounts
                               WHERE organization_id=? ORDER BY name,id LIMIT ?""",
                            (owner,company.MAX_MEMBERS+1)).fetchall()
        # Aggregate only; never fetch credential digests, tokens or route payloads.
        keys=db.execute("""SELECT k.account_id,COUNT(*) AS n FROM access_keys k
                           JOIN accounts a ON a.id=k.account_id
                           WHERE a.organization_id=? AND k.revoked=0 AND k.expires_at>?
                           GROUP BY k.account_id""",(owner,int(time.time()))).fetchall()
        counts={r["account_id"]:r["n"] for r in keys}
        jobs=db.execute("""SELECT status,COUNT(*) AS n FROM optimization_jobs
                           WHERE organization_id=? AND finished_at IS NULL GROUP BY status""",(owner,)).fetchall()
    return {"company":org,"usage":entitlements.overview(owner),
            "accounts":[dict(r,active=bool(r["active"]),active_keys=counts.get(r["id"],0)) for r in accounts[:company.MAX_MEMBERS]],
            "accounts_truncated":len(accounts)>company.MAX_MEMBERS,
            "outstanding_durable_jobs":{r["status"]:r["n"] for r in jobs}}


def audit_log(owner, limit=50):
    if not 1<=limit<=MAX_PAGE:
        raise ValueError("Limit must be 1 to 100")
    with storage.connect() as db:
        lifecycle.organization(db,owner)
        rows=db.execute("""SELECT id,operator_label,action,target_id,detail,created_at
                           FROM platform_audit WHERE organization_id=?
                           ORDER BY created_at DESC,id DESC LIMIT ?""",(owner,limit)).fetchall()
    return [dict(r) for r in rows]


def provision_account(owner,name,role="admin",days=7,*,operator_label):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        lifecycle.organization(db,owner,lock=True,require_active=True)
        result=_new_account(db,owner,name,role,days)
        lifecycle.audit(db,owner,operator_label,"account_created",result["account_id"],role)
        lifecycle.audit(db,owner,operator_label,"key_issued",result["key_id"])
        return result


def _account(db,owner,account):
    row=db.execute("SELECT id,active FROM accounts WHERE organization_id=? AND id=?",
                   (owner,account)).fetchone()
    if row is None:
        raise HTTPException(404,"Account not found")
    return row


def issue_account_key(owner,account,days=7,*,operator_label):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        lifecycle.organization(db,owner,lock=True,require_active=True)
        if not _account(db,owner,account)["active"]:
            raise HTTPException(409,"Account is disabled")
        result=company._new_key(db,account,days)
        lifecycle.audit(db,owner,operator_label,"key_issued",result["key_id"])
        return result


def _revoke_account(db,account):
    db.execute("UPDATE access_keys SET revoked=1 WHERE account_id=?",(account,))
    db.execute("DELETE FROM browser_sessions WHERE key_id IN (SELECT id FROM access_keys WHERE account_id=?)",(account,))


def revoke_account_key(owner,account,key,*,operator_label):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        lifecycle.organization(db,owner,lock=True)
        _account(db,owner,account)
        row=db.execute("SELECT revoked FROM access_keys WHERE id=? AND account_id=?",(key,account)).fetchone()
        if row is None:
            raise HTTPException(404,"Key not found")
        if not row["revoked"]:
            db.execute("UPDATE access_keys SET revoked=1 WHERE id=?",(key,))
            db.execute("DELETE FROM browser_sessions WHERE key_id=?",(key,))
            lifecycle.audit(db,owner,operator_label,"key_revoked",key)


def disable_account(owner,account,*,operator_label):
    with storage.connect() as db:
        lifecycle.begin_write(db)
        lifecycle.organization(db,owner,lock=True)
        if not _account(db,owner,account)["active"]:
            return
        db.execute("UPDATE accounts SET active=0 WHERE id=? AND organization_id=?",(account,owner))
        _revoke_account(db,account)
        lifecycle.audit(db,owner,operator_label,"account_disabled",account)


def set_active(owner,active,*,operator_label):
    """Suspension revokes credentials and cancels queued durable jobs atomically.

    Journal WRITE_LOCK precedes the organization row lock, matching submit.
    Already running operations are allowed to drain; no remote process kill.
    """
    with storage.connect() as db:
        lifecycle.begin_write(db)
        if db.postgres:
            db.execute("SELECT pg_advisory_xact_lock(?)",(WRITE_LOCK,))
        row=lifecycle.organization(db,owner,lock=True)
        if bool(row["active"])==active:
            return {"active":active,"cancelled_queued":0}
        db.execute("UPDATE organizations SET active=? WHERE id=?",(int(active),owner))
        cancelled=0
        if not active:
            # Driver credentials are separate from company access keys.
            # Resuming a company never restores revoked driver credentials.
            db.execute("DELETE FROM driver_sessions WHERE organization_id=?",(owner,))
            db.execute("UPDATE drivers SET credential_digest=NULL,credential_expires_at=NULL WHERE organization_id=?",(owner,))
            db.execute("""UPDATE access_keys SET revoked=1 WHERE account_id IN
                          (SELECT id FROM accounts WHERE organization_id=?)""",(owner,))
            db.execute("""DELETE FROM browser_sessions WHERE key_id IN
                          (SELECT k.id FROM access_keys k JOIN accounts a ON a.id=k.account_id
                           WHERE a.organization_id=?)""",(owner,))
            cancelled=db.execute("""UPDATE optimization_jobs SET status='cancelled',finished_at=?,payload_json=NULL
                                    WHERE organization_id=? AND status='queued'""",(now(),owner)).rowcount
            _prune(db,owner)
        lifecycle.audit(db,owner,operator_label,"company_resumed" if active else "company_suspended",
                        detail="" if active else "queued_cancelled="+str(cancelled))
        return {"active":active,"cancelled_queued":cancelled}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--actor",help="Operator attribution label (required for mutations)")
    sub=p.add_subparsers(dest="command",required=True)
    listing=sub.add_parser("list")
    listing.add_argument("--after",default="")
    listing.add_argument("--limit",type=int,default=50)
    show=sub.add_parser("show")
    show.add_argument("organization_id")
    log=sub.add_parser("audit")
    log.add_argument("organization_id")
    log.add_argument("--limit",type=int,default=50)
    create=sub.add_parser("onboard")
    create.add_argument("name")
    create.add_argument("admin_name")
    create.add_argument("--plan",choices=entitlements.PLANS,default="pilot")
    create.add_argument("--days",type=int,default=7)
    plan=sub.add_parser("set-plan")
    plan.add_argument("organization_id")
    plan.add_argument("plan",choices=entitlements.PLANS)
    for cmd in ("suspend","resume"):
        s=sub.add_parser(cmd)
        s.add_argument("organization_id")
    account=sub.add_parser("create-account")
    account.add_argument("organization_id")
    account.add_argument("name")
    account.add_argument("--role",choices=ROLES,default="admin")
    account.add_argument("--days",type=int,default=7)
    for cmd in ("issue-key","disable-account"):
        s=sub.add_parser(cmd)
        s.add_argument("organization_id")
        s.add_argument("account_id")
        if cmd=="issue-key":
            s.add_argument("--days",type=int,default=7)
    revoke=sub.add_parser("revoke-key")
    revoke.add_argument("organization_id")
    revoke.add_argument("account_id")
    revoke.add_argument("key_id")
    args=p.parse_args()
    read_only=args.command in ("list","show","audit")
    if not read_only and not args.actor:
        p.error("--actor is required before a mutation command")
    try:
        command=args.command
        if command=="list":
            result=list_companies(after=args.after,limit=args.limit)
        elif command=="show":
            result=detail(args.organization_id)
        elif command=="audit":
            result=audit_log(args.organization_id,args.limit)
        elif command=="onboard":
            result=onboard(args.name,args.admin_name,args.plan,args.days,operator_label=args.actor)
        elif command=="set-plan":
            entitlements.set_plan(args.organization_id,args.plan,operator_label=args.actor)
            result=entitlements.overview(args.organization_id)
        elif command in ("suspend","resume"):
            result=set_active(args.organization_id,command=="resume",operator_label=args.actor)
        elif command=="create-account":
            result=provision_account(args.organization_id,args.name,args.role,args.days,operator_label=args.actor)
        elif command=="issue-key":
            result=issue_account_key(args.organization_id,args.account_id,args.days,operator_label=args.actor)
        elif command=="revoke-key":
            revoke_account_key(args.organization_id,args.account_id,args.key_id,operator_label=args.actor)
            result={"revoked":True}
        else:
            disable_account(args.organization_id,args.account_id,operator_label=args.actor)
            result={"disabled":True}
        print(json.dumps(result,ensure_ascii=False,indent=2))
    except (HTTPException,ValueError) as exc:
        p.error(str(exc.detail if isinstance(exc,HTTPException) else exc))


if __name__=="__main__":
    main()
