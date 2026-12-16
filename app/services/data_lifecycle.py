"""Privileged tenant data lifecycle operations; never exposed over HTTP.

Exports are sensitive plaintext JSON. Destructive operations require an
explicit maintenance attestation, exact tenant confirmation, and exclusive
durable-supervisor lease. The lease cannot detect memory-mode API processes.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timezone
import json
from pathlib import Path

from fastapi import HTTPException

from app.services import lifecycle, storage
from app.services.backup import _private_output
from app.services.job_journal import LOCK


# Explicit scope predicates. No caller-controlled SQL identifiers.
# Order is also the deletion order, respecting foreign keys.
ACCOUNT_SCOPE = "account_id IN (SELECT id FROM accounts WHERE organization_id=?)"
SESSION_SCOPE = """key_id IN (SELECT k.id FROM access_keys k JOIN accounts a
                   ON a.id=k.account_id WHERE a.organization_id=?)"""
TENANT_TABLES = (
    ("browser_sessions", SESSION_SCOPE),
    ("access_keys", ACCOUNT_SCOPE),
    ("company_audit", "organization_id=?"),
    ("platform_audit", "organization_id=?"),
    ("driver_sessions", "organization_id=?"),
    ("delivery_exception_decisions", "organization_id=?"),
    ("delivery_notification_drafts", "organization_id=?"),
    ("delivery_attestations", "organization_id=?"),
    ("delivery_events", "organization_id=?"),
    ("driver_assignments", "organization_id=?"),
    ("drivers", "organization_id=?"),
    ("dispatches", "organization_id=?"),
    ("optimization_jobs", "organization_id=?"),
    ("optimization_job_requests", "organization_id=?"),
    ("optimization_runs", "organization_id=?"),
    ("planning_scenarios", "organization_id=?"),
    ("delivery_order_followups", "organization_id=?"),
    ("delivery_order_outcomes", "organization_id=?"),
    ("delivery_order_allocations", "organization_id=?"),
    ("delivery_orders", "organization_id=?"),
    ("customers", "organization_id=?"),
    ("fleet_profiles", "organization_id=?"),
    ("monthly_compute_usage", "organization_id=?"),
    ("accounts", "organization_id=?"),
    ("organizations", "id=?"),
)

# Customer-facing export allowlist. Platform-internal audit and browser
# sessions are deliberately omitted; credential metadata has no digests.
EXPORTS = (
    ("accounts", "id,name,role,active", "organization_id=?", "id"),
    ("access_keys", "id,account_id,expires_at,revoked", ACCOUNT_SCOPE, "id"),
    ("fleet_profiles", "id,name,created_at,depot_json,vehicles_json,solver_config_json", "organization_id=?", "id"),
    ("planning_scenarios", "id,name,revision,created_at,updated_at,payload_json", "organization_id=?", "id"),
    ("customers", "id,code,name,address,lat,lon,service_seconds,revision,created_at,updated_at", "organization_id=?", "code,id"),
    ("delivery_orders", "id,reference,customer_id,customer_code,customer_name,customer_address,lat,lon,delivery_date,demand,service_seconds,earliest_seconds,latest_seconds,priority,status,revision,created_at,updated_at", "organization_id=?", "delivery_date,reference"),
    ("delivery_order_allocations", "order_id,dispatch_id,booking_revision,reference,vehicle_id,stop_sequence,allocated_at", "organization_id=?", "order_id"),
    ("delivery_order_outcomes", "order_id,outcome,event_id,reason,handoff_method,recorded_at", "organization_id=?", "order_id"),
    ("delivery_order_followups", "order_id,actor_id,action,retry_order_id,retry_reference,retry_date,recorded_at", "organization_id=?", "order_id"),
    ("optimization_runs", "id,created_at,scenario_name,order_count,initial_distance_km,optimized_distance_km,savings_percent,feasible,request_json,response_json", "organization_id=?", "id"),
    ("optimization_jobs", "id,status,created_at,started_at,finished_at,payload_json,result_json,error_json", "organization_id=?", "id"),
    ("drivers", "id,name,active,created_at,created_by,credential_expires_at,credential_issued_at", "organization_id=?", "id"),
    ("driver_assignments", "id,dispatch_id,driver_id,vehicle_id,assigned_at,assigned_by,revoked_at,revoked_by", "organization_id=?", "id"),
    ("delivery_events", "id,dispatch_id,assignment_id,vehicle_id,stop_sequence,order_id,version,status,reason,recorded_at", "organization_id=?", "dispatch_id,vehicle_id,stop_sequence,version"),
    ("delivery_exception_decisions", "event_id,actor_id,action,recorded_at", "organization_id=?", "event_id"),
    ("delivery_attestations", "event_id,method", "organization_id=?", "event_id"),
    ("delivery_notification_drafts", "event_id,actor_id,language,template_version,message,approved_at", "organization_id=?", "event_id"),
    ("dispatches", "id,source_run_id,scenario_id,scenario_revision,delivery_date,shift_start,status,revision,approved_by,created_at,break_reviewed,snapshot_json,cancelled_at,cancelled_by", "organization_id=?", "id"),
    ("monthly_compute_usage", "period,optimization_attempts,evaluation_attempts", "organization_id=?", "period"),
    ("company_audit", "id,actor_id,target_id,action,created_at", "organization_id=?", "created_at,id"),
)


def _utc():
    return datetime.now(timezone.utc)


def _owner(owner):
    if not isinstance(owner,str) or not owner or len(owner)>128:
        raise ValueError("Explicit organization ID required")
    if not storage.database_url() and not storage.database_path().is_file():
        raise ValueError("Configured SQLite database does not exist")
    return owner


@contextmanager
def _snapshot():
    with storage.connect() as db:
        if db.postgres:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            db.execute("BEGIN")
        yield db


@contextmanager
def _maintenance(owner, confirm, offline):
    _owner(owner)
    if confirm!=owner or offline is not True:
        raise ValueError("Exact organization confirmation and offline maintenance required")
    # Same lease as the durable supervisor, without opening/recovering its journal.
    if storage.database_url():
        with storage.connect() as db:
            row=db.execute("SELECT pg_try_advisory_xact_lock(?) AS acquired",(LOCK,)).fetchone()
            if not row["acquired"]:
                raise RuntimeError("Durable supervisor is active; stop the API before maintenance")
            lifecycle.organization(db,owner,lock=True)
            yield db
    else:
        import fcntl
        path=storage.database_path().resolve()
        with open(str(path)+".jobs.lock","a") as lease:
            try:
                fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:
                raise RuntimeError("Durable supervisor is active; stop the API before maintenance") from None
            with storage.connect() as db:
                lifecycle.begin_write(db)
                lifecycle.organization(db,owner)
                yield db


def _counts(db, owner):
    return {table:db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {scope}",(owner,)).fetchone()["n"]
            for table,scope in TENANT_TABLES}


def _outstanding(db,owner):
    return db.execute("""SELECT COUNT(*) AS n FROM optimization_jobs
                         WHERE organization_id=? AND status NOT IN ('succeeded','failed','cancelled')""",
                      (owner,)).fetchone()["n"]


def inspect(owner):
    _owner(owner)
    with _snapshot() as db:
        org=lifecycle.organization(db,owner)
        return {"organization_id":owner,"active":bool(org["active"]),
                "outstanding_durable_jobs":_outstanding(db,owner),"row_counts":_counts(db,owner)}


def verify_erased(owner):
    """Check a deletion receipt's organization ID against a restored database."""
    _owner(owner)
    with _snapshot() as db:
        counts=_counts(db,owner)
        if any(counts.values()):
            raise RuntimeError("Organization data still exists; reconcile deletion before service resumes")
        return {"organization_id":owner,"absent":True,
                "scope":"configured application database only"}


def _decode(row):
    result=dict(row)
    for key in tuple(result):
        if key.endswith("_json"):
            value=result.pop(key)
            result[key[:-5]]=json.loads(value) if value is not None else None
    return result


def export_company(owner,destination):
    _owner(owner)
    with _private_output(destination) as temp:
        with _snapshot() as db, temp.open("w",encoding="utf-8") as stream:
            org=dict(lifecycle.organization(db,owner))
            header={"format":"routepilot-tenant-export","format_version":1,
                    "created_at":_utc().isoformat(),"organization":org,
                    "omitted":["authentication secrets and digests","browser sessions",
                               "platform-internal audit","external providers and backups"]}
            # Stream records individually rather than accumulating every payload.
            stream.write(json.dumps(header,ensure_ascii=False,allow_nan=False)[:-1])
            for table,columns,scope,order in EXPORTS:
                stream.write(",\n"+json.dumps(table)+":[")
                first=True
                for row in db.execute(f"SELECT {columns} FROM {table} WHERE {scope} ORDER BY {order}",(owner,)):
                    if not first:
                        stream.write(",")
                    json.dump(_decode(row),stream,ensure_ascii=False,allow_nan=False)
                    first=False
                stream.write("]")
            stream.write("}\n")
    return {"organization_id":owner,"format_version":1,"exported":True}


def _cutoff(before):
    try:
        parsed=date.fromisoformat(before)
    except (TypeError,ValueError):
        raise ValueError("Cutoff must be YYYY-MM-DD") from None
    if parsed.isoformat()!=before or parsed>_utc().date():
        raise ValueError("Cutoff must be a canonical UTC date, not in the future")
    return before


# Only dated operational snapshots, not saved drafts, accounts, plans or usage.
# Compare UTC calendar dates: existing timestamps are ISO UTC strings with
# differing subsecond precision. Unknown/malformed timestamps are retained.
RETENTION = (
    ("optimization_runs","created_at",""),
    ("optimization_jobs","finished_at"," AND status IN ('succeeded','failed','cancelled')"),
    ("dispatches","cancelled_at"," AND status='cancelled'"),
)


def _retention_ids(db,owner,before):
    ids={}
    for table,column,extra in RETENTION:
        rows=db.execute(f"SELECT id,{column} AS stamp FROM {table} WHERE organization_id=?"+extra,(owner,))
        selected=[]
        for row in rows:
            try:
                stamp=datetime.fromisoformat(row["stamp"])
                if stamp.utcoffset() is None or stamp.utcoffset().total_seconds()!=0:
                    continue
                if stamp.date().isoformat()<before:
                    selected.append(row["id"])
            except (TypeError,ValueError,OverflowError):
                continue
        ids[table]=selected
    return ids


def retention(owner,before,*,apply=False,confirm=None,offline=False,operator_label=None):
    _owner(owner)
    before=_cutoff(before)
    if not apply:
        with _snapshot() as db:
            lifecycle.organization(db,owner)
            ids=_retention_ids(db,owner,before)
            return {"organization_id":owner,"before_utc":before,"applied":False,
                    "eligible":{table:len(keys) for table,keys in ids.items()}}
    if not operator_label:
        raise ValueError("Operator label required")
    with _maintenance(owner,confirm,offline) as db:
        ids=_retention_ids(db,owner,before)
        deleted={}
        for table,keys in ids.items():
            deleted[table]=sum(db.execute(f"DELETE FROM {table} WHERE organization_id=? AND id=?",
                                          (owner,key)).rowcount for key in keys)
        lifecycle.audit(db,owner,operator_label,"operational_retention",
                        detail=json.dumps({"before_utc":before,"deleted":deleted},sort_keys=True))
        return {"organization_id":owner,"before_utc":before,"applied":True,"deleted":deleted}


def erase_company(owner,*,confirm,offline):
    with _maintenance(owner,confirm,offline) as db:
        org=lifecycle.organization(db,owner)
        if org["active"]:
            raise HTTPException(409,"Suspend company before deletion")
        if _outstanding(db,owner):
            raise HTTPException(409,"Outstanding durable jobs must be reconciled before deletion")
        deleted={}
        for table,scope in TENANT_TABLES:
            deleted[table]=db.execute(f"DELETE FROM {table} WHERE {scope}",(owner,)).rowcount
        if deleted["organizations"]!=1 or any(_counts(db,owner).values()):
            raise RuntimeError("Deletion verification failed; transaction rolled back")
        # Receipt is returned only after the transaction commits. No tenant
        # tombstone or name is retained in the application database.
        return {"organization_id":owner,"deleted_at":_utc().isoformat(),
                "deleted_rows":deleted,"scope":"configured application database only"}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    for name in ("inspect","export","retention","erase","verify-erased"):
        cmd=sub.add_parser(name)
        cmd.add_argument("organization_id")
        if name=="export":
            cmd.add_argument("destination",type=Path)
        if name=="retention":
            cmd.add_argument("--before",required=True)
            cmd.add_argument("--apply",action="store_true")
            cmd.add_argument("--actor")
        if name in ("retention","erase"):
            cmd.add_argument("--confirm")
            cmd.add_argument("--offline-maintenance",action="store_true")
    args=p.parse_args()
    try:
        if args.command=="inspect":
            result=inspect(args.organization_id)
        elif args.command=="verify-erased":
            result=verify_erased(args.organization_id)
        elif args.command=="export":
            result=export_company(args.organization_id,args.destination)
        elif args.command=="retention":
            result=retention(args.organization_id,args.before,apply=args.apply,
                             confirm=args.confirm,offline=args.offline_maintenance,
                             operator_label=args.actor)
        else:
            result=erase_company(args.organization_id,confirm=args.confirm,
                                 offline=args.offline_maintenance)
        print(json.dumps(result,indent=2,ensure_ascii=False))
    except (HTTPException,ValueError,RuntimeError,FileExistsError) as exc:
        p.exit(1,str(exc.detail if isinstance(exc,HTTPException) else exc)+"\n")
    except Exception:
        p.exit(1,"Data lifecycle operation failed; check database and destination permissions. No data printed.\n")


if __name__=="__main__":
    main()
