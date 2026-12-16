"""Operator-assigned commercial entitlements; no payment or invoicing system.

One UTC-calendar-month counter per tenant. A unit is an authenticated,
validated compute attempt, not a successful route or billable transaction.
All admission paths count once before runtime execution/queue admission.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import argparse
import json

from fastapi import HTTPException
from app.services import storage, lifecycle


@dataclass(frozen=True)
class Plan:
    max_orders: int
    max_vehicles: int
    monthly_attempts: int


# Proposed product policy, not a pricing commitment or capacity guarantee.
PLANS = {
    "pilot": Plan(250,30,2000),
    "starter": Plan(60,5,150),
    "growth": Plan(150,15,600),
    "scale": Plan(250,30,2000),
}


def period():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _row(db, owner, *, lock=False):
    suffix = " FOR UPDATE" if lock and db.postgres else ""
    row = db.execute("SELECT plan FROM organizations WHERE id=?" + suffix,(owner,)).fetchone()
    if row is None:
        raise HTTPException(404,"Company not found")
    return row["plan"]


def _usage(db, owner, month):
    row = db.execute("""SELECT optimization_attempts,evaluation_attempts FROM monthly_compute_usage
                       WHERE organization_id=? AND period=?""",(owner,month)).fetchone()
    return (row["optimization_attempts"],row["evaluation_attempts"]) if row else (0,0)


def overview(owner):
    month=period()
    if owner is None:
        return {"plan":"local","period":month,"max_orders":250,"max_vehicles":30,
                "monthly_attempts":None,"optimization_attempts":None,
                "evaluation_attempts":None,"remaining_attempts":None}
    with storage.connect() as db:
        # One statement gives a consistent plan/counter snapshot.
        row=db.execute("""SELECT o.plan,COALESCE(u.optimization_attempts,0) AS optimizations,
                         COALESCE(u.evaluation_attempts,0) AS evaluations
                         FROM organizations o LEFT JOIN monthly_compute_usage u
                         ON o.id=u.organization_id AND u.period=? WHERE o.id=?""",(month,owner)).fetchone()
        if row is None:
            raise HTTPException(404,"Company not found")
        plan=PLANS[row["plan"]]
        used=row["optimizations"]+row["evaluations"]
        return {"plan":row["plan"],"period":month,"max_orders":plan.max_orders,
                "max_vehicles":plan.max_vehicles,"monthly_attempts":plan.monthly_attempts,
                "optimization_attempts":row["optimizations"],"evaluation_attempts":row["evaluations"],
                "remaining_attempts":max(0,plan.monthly_attempts-used)}


def reserve(owner, orders, vehicles, kind):
    if kind not in ("optimization","evaluation"):
        raise ValueError("Unknown compute kind")
    if owner is None:
        return
    with storage.connect() as db:
        if not db.postgres:
            db.execute("BEGIN IMMEDIATE")
        charge(db,owner,orders,vehicles,kind)


def charge(db, owner, orders, vehicles, kind):
    """Count one attempt inside the caller's write transaction.

    Used by reserve() and by the durable job journal, which must commit the
    charge, idempotency key and admission decision atomically (Sprint 22A).
    Raises before writing anything when a plan limit or the allowance is hit.
    """
    if kind not in ("optimization","evaluation"):
        raise ValueError("Unknown compute kind")
    if owner is None:
        return
    name=lifecycle.organization(db,owner,lock=True,require_active=True)['plan']
    plan=PLANS[name]
    if orders>plan.max_orders or vehicles>plan.max_vehicles:
        raise HTTPException(403,"Company plan order or vehicle limit exceeded")
    # Resolve the UTC month after acquiring the tenant lock.
    month=period()
    optimizations,evaluations=_usage(db,owner,month)
    if optimizations+evaluations>=plan.monthly_attempts:
        raise HTTPException(429,"Company monthly compute allowance exhausted")
    db.execute("""INSERT INTO monthly_compute_usage(organization_id,period,optimization_attempts,evaluation_attempts)
                  VALUES (?,?,?,?) ON CONFLICT(organization_id,period) DO UPDATE SET
                  optimization_attempts=monthly_compute_usage.optimization_attempts+excluded.optimization_attempts,
                  evaluation_attempts=monthly_compute_usage.evaluation_attempts+excluded.evaluation_attempts""",
               (owner,month,int(kind=="optimization"),int(kind=="evaluation")))


def set_plan(owner, name, operator_label='legacy-cli'):
    if name not in PLANS:
        raise ValueError("Unknown plan")
    with storage.connect() as db:
        if not db.postgres:
            db.execute("BEGIN IMMEDIATE")
        old=lifecycle.organization(db,owner,lock=True)["plan"]
        if old!=name:
            db.execute("UPDATE organizations SET plan=? WHERE id=?",(name,owner))
            lifecycle.audit(db,owner,operator_label,"plan_changed",detail=old+" -> "+name)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    show=sub.add_parser("show")
    show.add_argument("organization_id")
    change=sub.add_parser("set-plan")
    change.add_argument("organization_id")
    change.add_argument("plan",choices=list(PLANS))
    args=parser.parse_args()
    try:
        if args.command=="set-plan":
            set_plan(args.organization_id,args.plan)
        print(json.dumps(overview(args.organization_id),indent=2))
    except HTTPException as exc:
        parser.error(str(exc.detail))


if __name__=="__main__":
    main()
