"""Persistent FIFO queue and atomic result/history commit.

One supervisor per database; PostgreSQL advisory session lock or POSIX local
file lock. Epoch checks fence writes from an obsolete supervisor.
"""
import json
import os
import time
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException
from app import db as history
from app.services import storage, lifecycle, entitlements, job_idempotency as keys
from app.services.jobs import now, TERMINAL

LOCK = 11601302
WRITE_LOCK = 11601303
MAX_FINISHED = 32


def enabled():
    from app.services.security import production
    mode = os.environ.get("ROUTEPILOT_JOB_STORE", "").strip() or ("durable" if production() else "memory")
    if mode not in ("durable", "memory") or (production() and mode != "durable"):
        raise RuntimeError("Invalid job store: production requires durable jobs")
    return mode == "durable"


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _snapshot(row, *, include_result=True):
    value = {k: row[k] for k in ("id","status","created_at","started_at","finished_at")}
    value["error"] = json.loads(row["error_json"]) if row["error_json"] else None
    if include_result:
        value["result"] = json.loads(row["result_json"]) if row["result_json"] else None
    return value


def _prune(db, owner):
    where, params = history._scope(owner)
    db.execute(f"""DELETE FROM optimization_jobs WHERE {where} AND finished_at IS NOT NULL
        AND id NOT IN (SELECT id FROM optimization_jobs WHERE {where} AND finished_at IS NOT NULL
                       ORDER BY finished_at DESC,id DESC LIMIT ?)""",
        (*params, *params, MAX_FINISHED))


class Journal:
    def __init__(self):
        self.epoch = uuid4().hex
        self.lease = None

    def open(self):
        if storage.database_url():
            import psycopg
            lease = psycopg.connect(storage.database_url(), autocommit=True, connect_timeout=5)
            try:
                if not lease.execute("SELECT pg_try_advisory_lock(%s)", (LOCK,)).fetchone()[0]:
                    raise RuntimeError("Another durable job supervisor is active")
            except BaseException:
                lease.close()
                raise
        else:
            import fcntl
            path = storage.database_path().resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            lease = open(str(path) + ".jobs.lock", "a")
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                lease.close()
                raise RuntimeError("Another durable job supervisor is active") from None
        self.lease = lease
        try:
            with self.transaction(check=False) as db:
                db.execute("DELETE FROM job_supervisor")
                db.execute("INSERT INTO job_supervisor(id,epoch) VALUES (1,?)", (self.epoch,))
                owners = db.execute("SELECT DISTINCT organization_id FROM optimization_jobs WHERE status IN ('running','cancelling')").fetchall()
                db.execute("""UPDATE optimization_jobs SET status='failed',finished_at=?,payload_json=NULL,error_json=?
                              WHERE status='running'""",
                           (now(), _json({"status_code":503,"detail":"Calculation interrupted by restart; submit again"})))
                db.execute("""UPDATE optimization_jobs SET status='cancelled',finished_at=?,payload_json=NULL
                              WHERE status='cancelling'""", (now(),))
                for row in owners:
                    _prune(db,row["organization_id"])
                db.execute("DELETE FROM optimization_job_requests WHERE expires_at<=?",(int(time.time()),))
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.lease is not None:
            self.lease.close()
            self.lease = None

    @contextmanager
    def transaction(self, check=True):
        with storage.connect() as db:
            if db.postgres:
                db.execute("SELECT pg_advisory_xact_lock(?)", (WRITE_LOCK,))
            else:
                db.execute("BEGIN IMMEDIATE")
            if check:
                row = db.execute("SELECT epoch FROM job_supervisor WHERE id=1").fetchone()
                if row is None or row["epoch"] != self.epoch or self.lease is None:
                    raise RuntimeError("Durable job supervisor lost ownership")
            yield db

    def submit(self, owner, payload, max_per_owner=None):
        return self.submit_request(owner,payload,max_per_owner)[0]

    def submit_request(self, owner, payload, max_per_owner=None, *, request_key=None,
                       request_hash=None, usage=None):
        """Admit one job; returns (snapshot, replayed).

        Key lookup, usage charge, idempotency record, admission decision and
        job insert share one serialized transaction (advisory lock on
        PostgreSQL, BEGIN IMMEDIATE on SQLite) plus a UNIQUE key constraint.
        usage=(orders, vehicles) charges one monthly optimization attempt.
        A queue/outstanding-limit rejection still commits the charge (the
        documented attempt policy) but at most once per idempotency key.
        """
        if request_key is not None and request_hash is None:
            raise ValueError("Idempotency key requires a request fingerprint")
        rejection = None
        with self.transaction() as db:
            if owner is not None:
                lifecycle.organization(db,owner,lock=True,require_active=True)
            known = None
            if request_key is not None:
                scope, stamp = keys.scope(owner), int(time.time())
                # An expired key is treated as never used.
                db.execute("DELETE FROM optimization_job_requests WHERE scope=? AND expires_at<=?",(scope,stamp))
                known = db.execute("SELECT * FROM optimization_job_requests WHERE scope=? AND request_key=?",
                                   (scope,request_key)).fetchone()
                if known is not None:
                    if known["request_hash"] != request_hash:
                        raise HTTPException(409,keys.CONFLICT)
                    if known["job_id"] is not None:
                        row = db.execute("SELECT * FROM optimization_jobs WHERE id=?",(known["job_id"],)).fetchone()
                        if row is None:
                            # Never silently create a second job for an unexpired key.
                            raise HTTPException(410,keys.EXPIRED)
                        return _snapshot(row),True
                else:
                    if usage is not None:
                        entitlements.charge(db,owner,*usage,"optimization")
                    db.execute("""INSERT INTO optimization_job_requests
                                  (scope,request_key,organization_id,request_hash,job_id,created_at,expires_at)
                                  VALUES (?,?,?,?,NULL,?,?)""",
                               (scope,request_key,owner,request_hash,now(),stamp+keys.RETENTION_SECONDS))
            elif usage is not None:
                entitlements.charge(db,owner,*usage,"optimization")
            queued = db.execute("SELECT COUNT(*) AS n FROM optimization_jobs WHERE status='queued'").fetchone()["n"]
            if queued >= 8:
                rejection = HTTPException(503,"Optimization job queue full",headers={"Retry-After":"1"})
            elif max_per_owner:
                where, params = history._scope(owner)
                count = db.execute(f"SELECT COUNT(*) AS n FROM optimization_jobs WHERE {where} AND finished_at IS NULL", params).fetchone()["n"]
                if count >= max_per_owner:
                    rejection = HTTPException(429,"Company outstanding job limit reached",headers={"Retry-After":"5"})
            if rejection is None:
                job_id = uuid4().hex
                db.execute("INSERT INTO optimization_jobs(id,organization_id,status,created_at,payload_json) VALUES (?,?,'queued',?,?)",
                           (job_id,owner,now(),_json(payload)))
                if request_key is not None:
                    db.execute("UPDATE optimization_job_requests SET job_id=? WHERE scope=? AND request_key=?",
                               (job_id,keys.scope(owner),request_key))
                return _snapshot(db.execute("SELECT * FROM optimization_jobs WHERE id=?",(job_id,)).fetchone()),False
        # Commit the charge and key record first; the client may retry the
        # same key later without another charge.
        raise rejection

    def claim(self):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM optimization_jobs WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE optimization_jobs SET status='running',started_at=? WHERE id=?", (now(),row["id"]))
            return row["id"],row["organization_id"],json.loads(row["payload_json"])

    def get(self, job_id, owner):
        where, params = history._scope(owner)
        with storage.connect() as db:
            row = db.execute(f"SELECT * FROM optimization_jobs WHERE id=? AND {where}",(job_id,*params)).fetchone()
            if row is None:
                raise HTTPException(404,"Optimization job not found")
            return _snapshot(row)

    def list(self, owner):
        where, params = history._scope(owner)
        with storage.connect() as db:
            rows = db.execute(f"SELECT * FROM optimization_jobs WHERE {where} ORDER BY created_at DESC,id DESC",params).fetchall()
            return [_snapshot(row,include_result=False) for row in rows]

    def cancel(self, job_id, owner):
        where, params = history._scope(owner)
        with self.transaction() as db:
            row = db.execute(f"SELECT * FROM optimization_jobs WHERE id=? AND {where}",(job_id,*params)).fetchone()
            if row is None:
                raise HTTPException(404,"Optimization job not found")
            if row["status"] == "queued":
                db.execute("UPDATE optimization_jobs SET status='cancelled',finished_at=?,payload_json=NULL WHERE id=?",(now(),job_id))
            elif row["status"] == "running":
                db.execute("UPDATE optimization_jobs SET status='cancelling' WHERE id=?",(job_id,))
            result = _snapshot(db.execute("SELECT * FROM optimization_jobs WHERE id=?",(job_id,)).fetchone())
            _prune(db,owner)
            return result

    def finish(self, job_id, result=None, error=None, cancelled=False):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM optimization_jobs WHERE id=?",(job_id,)).fetchone()
            if row is None or row["status"] in TERMINAL:
                return
            if cancelled or row["status"] == "cancelling":
                status, result, error = "cancelled", None, None
            elif result is not None:
                payload = json.loads(row["payload_json"])
                history.insert_run(db,payload.get("scenario_name") or payload["depot"].get("address") or "Daily plan",
                                   payload,result,organization_id=row["organization_id"])
                status = "succeeded"
            else:
                status = "failed"
            db.execute("""UPDATE optimization_jobs SET status=?,finished_at=?,payload_json=NULL,result_json=?,error_json=?
                          WHERE id=?""",
                       (status,now(),_json(result) if result is not None else None,
                        _json(error) if error is not None else None,job_id))
            _prune(db,row["organization_id"])
