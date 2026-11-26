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
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from app.services.storage import connect
from app.services import lifecycle
from app.services.security import enforce_actor, production

ROLES = ("admin", "dispatcher", "viewer")
SESSION_COOKIE = 'routepilot_session'
SESSION_SECONDS = 8 * 3600
MAX_SESSIONS_PER_KEY = 10
SESSION_LOCK = 11601301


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
        lifecycle.begin_write(db)
        lifecycle.organization(db, organization_id, lock=True, require_active=True)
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
        lifecycle.begin_write(db)
        account = db.execute("SELECT organization_id FROM accounts WHERE id=?", (account_id,)).fetchone()
        if account is None:
            raise HTTPException(404, "Account not found")
        lifecycle.organization(db, account["organization_id"], lock=True, require_active=True)
        active = db.execute("SELECT active FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not active["active"]:
            raise HTTPException(409, "Account is disabled")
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
            JOIN organizations o ON o.id=a.organization_id
            WHERE k.token_digest=? AND k.revoked=0 AND k.expires_at>? AND a.active=1 AND o.active=1
        """, (digest(token), int(time.time()))).fetchone()
    return Principal(row["organization_id"], row["id"], row["role"]) if row else None


def browser_origin():
    origin = os.environ.get("ROUTEPILOT_PUBLIC_ORIGIN", "http://localhost:8000").strip()
    parsed = urlsplit(origin)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or
            parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise RuntimeError("Invalid ROUTEPILOT_PUBLIC_ORIGIN (scheme and host only)")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("Browser authentication requires HTTPS outside loopback")
    return origin


def require_origin(request: Request):
    # Cookie-authenticated writes and credential exchange require an exact,
    # operator-configured origin, independent of untrusted Host headers.
    if request.headers.get("Origin") != browser_origin():
        raise HTTPException(403, "Browser origin rejected")


def create_session(token):
    if not token.startswith("rp_") or len(token) != 46 or not token.isascii():
        return None
    now = int(time.time())
    with connect() as db:
        if production():
            if db.postgres:
                db.execute('SELECT pg_advisory_xact_lock(?)', (SESSION_LOCK,))
            else:
                db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT k.id,k.expires_at FROM access_keys k JOIN accounts a ON a.id=k.account_id JOIN organizations o ON o.id=a.organization_id WHERE k.token_digest=? AND k.revoked=0 AND k.expires_at>? AND a.active=1 AND o.active=1",
                         (digest(token), now)).fetchone()
        if row is None:
            return None
        session = "rs_" + secrets.token_urlsafe(32)
        expires = min(row["expires_at"], now + SESSION_SECONDS)
        db.execute("DELETE FROM browser_sessions WHERE expires_at<=?", (now,))
        if production():
            count = db.execute("SELECT COUNT(*) AS n FROM browser_sessions WHERE key_id=?", (row["id"],)).fetchone()["n"]
            if count >= MAX_SESSIONS_PER_KEY:
                raise HTTPException(429, "Session limit reached; sign out on another device or wait for expiry", headers={"Retry-After": "60"})
        db.execute("INSERT INTO browser_sessions(token_digest,key_id,expires_at) VALUES (?,?,?)",
                   (digest(session), row["id"], expires))
    return session, expires - now


def session_actor(token):
    if not token.startswith("rs_") or len(token) != 46 or not token.isascii():
        return None
    now = int(time.time())
    with connect() as db:
        row = db.execute("""
            SELECT a.id,a.organization_id,a.role FROM browser_sessions s
            JOIN access_keys k ON s.key_id=k.id
            JOIN accounts a ON k.account_id=a.id
            JOIN organizations o ON o.id=a.organization_id
            WHERE s.token_digest=? AND s.expires_at>? AND k.expires_at>? AND k.revoked=0 AND a.active=1 AND o.active=1
        """, (digest(token), now, now)).fetchone()
    return Principal(row["organization_id"], row["id"], row["role"]) if row else None


def end_session(token):
    if token.startswith("rs_") and len(token) == 46 and token.isascii():
        with connect() as db:
            db.execute("DELETE FROM browser_sessions WHERE token_digest=?", (digest(token),))


def principal(request: Request) -> Principal:
    # Legacy local mode can only see explicitly unowned data; it never grants
    # access to any organization, even if a token is supplied.
    if not enabled():
        return Principal(None, None, "admin")
    authorization = request.headers.get("Authorization")
    if authorization is not None:
        scheme, _, token = authorization.partition(" ")
        actor = authenticate(token) if scheme.lower() == "bearer" else None
    else:
        actor = session_actor(request.cookies.get(SESSION_COOKIE, ""))
        if actor is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
            require_origin(request)
    if actor is None:
        raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})
    enforce_actor(request, actor)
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
