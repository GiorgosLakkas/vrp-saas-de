"""Shared tenant lifecycle checks for trusted internal transactions."""
import time
from uuid import uuid4

from fastapi import HTTPException


def begin_write(db):
    if not db.postgres:
        db.execute("BEGIN IMMEDIATE")


def organization(db, owner, *, lock=False, require_active=False):
    suffix=" FOR UPDATE" if lock and db.postgres else ""
    row=db.execute("SELECT id,name,plan,active FROM organizations WHERE id=?"+suffix,(owner,)).fetchone()
    if row is None:
        raise HTTPException(404,"Company not found")
    if require_active and not row["active"]:
        raise HTTPException(403,"Company is suspended")
    return row


def audit(db, owner, operator_label, action, target=None, detail=""):
    label=operator_label.strip()
    if not label or len(label)>120 or any(ord(c)<32 for c in label):
        raise ValueError("Invalid operator label")
    db.execute("""INSERT INTO platform_audit(id,organization_id,operator_label,action,target_id,detail,created_at)
                  VALUES (?,?,?,?,?,?,?)""",
               (uuid4().hex,owner,label,action,target,detail,int(time.time())))
