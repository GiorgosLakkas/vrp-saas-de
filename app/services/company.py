"""Tenant-scoped team administration for the operator-provisioned private beta.

Company administrators manage dispatchers and viewers only. Administrator
provisioning and recovery remain operator tasks. All mutations are serialized
and audited in the same database transaction; secrets are never audited.
"""
from contextlib import contextmanager
import secrets
import time
from uuid import uuid4

from fastapi import HTTPException
from app.services.auth import Principal, digest
from app.services.storage import connect
from app.services import lifecycle

MEMBER_ROLES = ("dispatcher", "viewer")
MAX_MEMBERS = 100
MAX_ACTIVE_KEYS = 5
ADMIN_LOCK = 11601202


@contextmanager
def admin_transaction(actor: Principal, *, write=False):
    if actor.organization_id is None or actor.account_id is None or actor.role != "admin":
        raise HTTPException(403, "Company administrator required")
    with connect() as db:
        if write:
            if db.postgres:
                db.execute("SELECT pg_advisory_xact_lock(?)", (ADMIN_LOCK,))
            else:
                db.execute("BEGIN IMMEDIATE")
        lifecycle.organization(db, actor.organization_id, lock=write, require_active=True)
        admin = db.execute(
            "SELECT id FROM accounts WHERE id=? AND organization_id=? AND role='admin' AND active=1",
            (actor.account_id, actor.organization_id),
        ).fetchone()
        if admin is None:
            raise HTTPException(403, "Company administrator required")
        yield db


def _target(db, actor, account_id):
    row = db.execute(
        "SELECT id,role,active FROM accounts WHERE id=? AND organization_id=?",
        (account_id, actor.organization_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Member not found")
    if row["role"] == "admin":
        raise HTTPException(403, "Administrator accounts are managed by the operator")
    return row


def _audit(db, actor, target_id, action):
    db.execute(
        "INSERT INTO company_audit(id,organization_id,actor_id,target_id,action,created_at) VALUES (?,?,?,?,?,?)",
        (uuid4().hex, actor.organization_id, actor.account_id, target_id, action, int(time.time())),
    )


def _new_key(db, account_id, days):
    if not 1 <= days <= 90:
        raise HTTPException(422, "Key lifetime must be 1 to 90 days")
    now = int(time.time())
    count = db.execute(
        "SELECT COUNT(*) AS n FROM access_keys WHERE account_id=? AND revoked=0 AND expires_at>?",
        (account_id, now),
    ).fetchone()["n"]
    if count >= MAX_ACTIVE_KEYS:
        raise HTTPException(409, "Active key limit reached; revoke an existing key first")
    token = "rp_" + secrets.token_urlsafe(32)
    key_id, expires = uuid4().hex, now + days * 86400
    db.execute("INSERT INTO access_keys(id,account_id,token_digest,expires_at) VALUES (?,?,?,?)",
               (key_id, account_id, digest(token), expires))
    return {"key_id": key_id, "token": token, "expires_at": expires}


def list_members(actor):
    with admin_transaction(actor) as db:
        rows = db.execute(
            "SELECT id,name,role,active FROM accounts WHERE organization_id=? ORDER BY name,id",
            (actor.organization_id,),
        ).fetchall()
        keys = db.execute("""
            SELECT k.id,k.account_id,k.expires_at,k.revoked FROM access_keys k
            JOIN accounts a ON a.id=k.account_id
            WHERE a.organization_id=? AND a.role<>'admin'
            ORDER BY k.expires_at DESC,k.id
        """, (actor.organization_id,)).fetchall()
        by_account = {}
        now = int(time.time())
        for k in keys:
            by_account.setdefault(k["account_id"], []).append({
                "id": k["id"], "expires_at": k["expires_at"],
                "status": "revoked" if k["revoked"] else ("expired" if k["expires_at"] <= now else "active"),
            })
        return [{"id": r["id"], "name": r["name"], "role": r["role"],
                 "active": bool(r["active"]), "keys": by_account.get(r["id"], [])}
                for r in rows]


def create_member(actor, name, role, days):
    name = name.strip()
    if not name or len(name) > 120 or role not in MEMBER_ROLES:
        raise HTTPException(422, "Invalid member name or role")
    with admin_transaction(actor, write=True) as db:
        count = db.execute("SELECT COUNT(*) AS n FROM accounts WHERE organization_id=?",
                           (actor.organization_id,)).fetchone()["n"]
        if count >= MAX_MEMBERS:
            raise HTTPException(409, "Company member limit reached")
        account_id = uuid4().hex
        db.execute("INSERT INTO accounts(id,organization_id,name,role) VALUES (?,?,?,?)",
                   (account_id, actor.organization_id, name, role))
        key = _new_key(db, account_id, days)
        _audit(db, actor, account_id, "member_created")
        return {"account_id": account_id, **key}


def issue_member_key(actor, account_id, days):
    with admin_transaction(actor, write=True) as db:
        row = _target(db, actor, account_id)
        if not row["active"]:
            raise HTTPException(409, "Member is disabled")
        key = _new_key(db, account_id, days)
        _audit(db, actor, account_id, "key_issued")
        return key


def change_role(actor, account_id, role):
    if role not in MEMBER_ROLES:
        raise HTTPException(422, "Invalid member role")
    with admin_transaction(actor, write=True) as db:
        row = _target(db, actor, account_id)
        if not row["active"]:
            raise HTTPException(409, "Member is disabled")
        if row["role"] != role:
            db.execute("UPDATE accounts SET role=? WHERE id=? AND organization_id=?",
                       (role, account_id, actor.organization_id))
            _audit(db, actor, account_id, "role_changed_to_" + role)


def disable_member(actor, account_id):
    with admin_transaction(actor, write=True) as db:
        row = _target(db, actor, account_id)
        if row["active"]:
            db.execute("UPDATE accounts SET active=0 WHERE id=? AND organization_id=?",
                       (account_id, actor.organization_id))
            db.execute("UPDATE access_keys SET revoked=1 WHERE account_id=?", (account_id,))
            _audit(db, actor, account_id, "member_disabled")


def revoke_member_key(actor, account_id, key_id):
    with admin_transaction(actor, write=True) as db:
        _target(db, actor, account_id)
        row = db.execute("SELECT revoked FROM access_keys WHERE id=? AND account_id=?",
                         (key_id, account_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Key not found")
        if not row["revoked"]:
            db.execute("UPDATE access_keys SET revoked=1 WHERE id=? AND account_id=?", (key_id, account_id))
            _audit(db, actor, account_id, "key_revoked")


def list_audit(actor):
    with admin_transaction(actor) as db:
        rows = db.execute("""
            SELECT id,actor_id,target_id,action,created_at FROM company_audit
            WHERE organization_id=? ORDER BY created_at DESC,id DESC LIMIT 100
        """, (actor.organization_id,)).fetchall()
        return [dict(row) for row in rows]
