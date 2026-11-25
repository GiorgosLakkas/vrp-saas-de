"""Operator-provisioned, expiring bearer credentials for a private B2B beta.

Only SHA-256 digests of cryptographically random 256-bit secrets are stored.
This is not a password login, self-service signup or identity provider.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import time
from dataclasses import dataclass
from uuid import uuid4

from fastapi import HTTPException, Request
from app.services.storage import connect

ROLES = ("admin", "dispatcher", "viewer")


@dataclass(frozen=True)
class Principal:
    organization_id: str | None
    account_id: str | None
    role: str


def enabled():
    value = os.environ.get("ROUTEPILOT_AUTH_MODE", "local").strip().lower()
    if value not in ("local", "required"):
        raise RuntimeError("Invalid ROUTEPILOT_AUTH_MODE")
    return value == "required"


def create_organization(name):
    if not name.strip():
        raise ValueError("Organization name required")
    org_id = uuid4().hex
    with connect() as db:
        db.execute("INSERT INTO organizations(id,name) VALUES (?,?)", (org_id, name.strip()))
    return org_id


def create_account(organization_id, name, role):
    if role not in ROLES or not name.strip():
        raise ValueError("Invalid account name or role")
    account_id = uuid4().hex
    with connect() as db:
        db.execute("INSERT INTO accounts(id,organization_id,name,role) VALUES (?,?,?,?)",
                   (account_id, organization_id, name.strip(), role))
    return account_id


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def issue_key(account_id, days=7):
    if not 1 <= days <= 90:
        raise ValueError("Key lifetime must be 1 to 90 days")
    token = "rp_" + secrets.token_urlsafe(32)
    key_id = uuid4().hex
    with connect() as db:
        db.execute("INSERT INTO access_keys(id,account_id,token_digest,expires_at) VALUES (?,?,?,?)",
                   (key_id, account_id, digest(token), int(time.time()) + days * 86400))
    return key_id, token


def revoke_key(key_id):
    with connect() as db:
        return db.execute("UPDATE access_keys SET revoked=1 WHERE id=?", (key_id,)).rowcount == 1


def authenticate(token):
    if not token.startswith("rp_") or len(token) != 46 or not token.isascii():
        return None
    with connect() as db:
        row = db.execute("""
            SELECT a.id,a.organization_id,a.role FROM access_keys k
            JOIN accounts a ON a.id=k.account_id
            WHERE k.token_digest=? AND k.revoked=0 AND k.expires_at>?
        """, (digest(token), int(time.time()))).fetchone()
    return Principal(row["organization_id"], row["id"], row["role"]) if row else None


def principal(request: Request) -> Principal:
    # Legacy local mode can only see explicitly unowned data; it never grants
    # access to any organization, even if a token is supplied.
    if not enabled():
        return Principal(None, None, "admin")
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    actor = authenticate(token) if scheme.lower() == "bearer" else None
    if actor is None:
        raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})
    if request.method not in ("GET", "HEAD", "OPTIONS") and actor.role == "viewer":
        raise HTTPException(403, "Read-only account")
    return actor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    org = sub.add_parser("create-org")
    org.add_argument("name")
    account = sub.add_parser("create-account")
    account.add_argument("organization_id")
    account.add_argument("name")
    account.add_argument("--role", choices=ROLES, default="dispatcher")
    key = sub.add_parser("issue-key")
    key.add_argument("account_id")
    key.add_argument("--days", type=int, default=7)
    revoke = sub.add_parser("revoke-key")
    revoke.add_argument("key_id")
    args = parser.parse_args()
    if args.command == "create-org":
        print(create_organization(args.name))
    elif args.command == "create-account":
        print(create_account(args.organization_id, args.name, args.role))
    elif args.command == "issue-key":
        key_id, token = issue_key(args.account_id, args.days)
        print("Key ID:", key_id)
        print("Bearer token (shown once):", token)
    elif not revoke_key(args.key_id):
        parser.error("Unknown key ID")


if __name__ == "__main__":
    main()
