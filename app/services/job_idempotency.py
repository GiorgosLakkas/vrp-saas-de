"""Idempotency-Key helpers for optimization-job submissions (Sprint 22A).

A key identifies one client intent. It is tenant-scoped, bound to a SHA-256
fingerprint of the validated, normalized OptimizationRequest, and retained
for RETENTION_SECONDS from first use, independent of the job's own retention.
No HTTP, solver or browser-storage concerns live here.
"""
from __future__ import annotations

import hashlib
import json
import re

from fastapi import HTTPException

HEADER = "Idempotency-Key"
# Same alphabet and bounds as the dispatch release and driver event request_key.
_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
RETENTION_SECONDS = 24 * 60 * 60

CONFLICT = "Idempotency-Key was used with a different optimization request"
EXPIRED = ("Optimization job for this Idempotency-Key is no longer retained; "
           "check optimization history or submit with a new key")


def validate(key: str | None) -> str | None:
    if key is None:
        return None
    if not _PATTERN.fullmatch(key):
        raise HTTPException(422, "Idempotency-Key must be 16-128 characters of A-Z, a-z, 0-9, '_' or '-'")
    return key


def fingerprint(payload: dict) -> str:
    """Hash of the validated request after defaults are applied.

    Key order and whitespace in the client's JSON therefore do not matter,
    while any change to depot, fleet, orders or solver settings does.
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def scope(owner: str | None) -> str:
    # '' is trusted unowned local mode; organization IDs are never empty.
    return owner or ""
