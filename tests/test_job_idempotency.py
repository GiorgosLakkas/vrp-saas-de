"""Sprint 22A: idempotent optimization-job submissions.

Journal contracts run against SQLite and, when ROUTEPILOT_TEST_POSTGRES_URL is
set, a disposable PostgreSQL 16 schema. Concurrency uses real threads and
separate database connections, not mocks.
"""
import asyncio
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.services import auth, entitlements, job_journal, storage
from app.services import job_idempotency as keys
from app.services.jobs import JobManager, TERMINAL


@pytest.fixture(params=["sqlite", "postgres"])
def backend(request, monkeypatch, tmp_path):
    if request.param == "sqlite":
        monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "idempotency.db"))
        yield "sqlite"
        return
    url = os.environ.get("ROUTEPILOT_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set ROUTEPILOT_TEST_POSTGRES_URL to a disposable PostgreSQL database")
    import psycopg
    from psycopg import sql
    schema = "routepilot_test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        parts = urlsplit(url)
        params = [(k, v) for k, v in parse_qsl(parts.query) if k != "options"]
        params.append(("options", "-csearch_path=" + schema))
        monkeypatch.setenv("ROUTEPILOT_DATABASE_URL", urlunsplit(parts._replace(query=urlencode(params))))
        try:
            yield "postgres"
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


REQUEST = {"depot": {"lat": 48.13, "lon": 11.57}, "orders": [{"id": "A"}], "vehicles": [{"id": "V"}]}
OTHER = {**REQUEST, "orders": [{"id": "B"}]}
USAGE = (1, 1)


def key(label="k"):
    return (label + "-" + uuid4().hex)[:40]


def attempts(owner):
    return entitlements.overview(owner)["optimization_attempts"]


def count(table, where="1=1", params=()):
    with storage.connect() as db:
        return db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params).fetchone()["n"]


@pytest.fixture
def journal(backend):
    value = job_journal.Journal()
    value.open()
    try:
        yield value
    finally:
        value.close()


def submit(journal, owner, payload=REQUEST, request_key=None, max_per_owner=None, usage=USAGE):
    return journal.submit_request(owner, payload, max_per_owner, request_key=request_key,
                                  request_hash=keys.fingerprint(payload) if request_key else None,
                                  usage=usage)


def test_first_replay_conflict_and_tenant_scope(journal):
    a, b = auth.create_organization("A"), auth.create_organization("B")
    k = key()
    first, replayed = submit(journal, a, request_key=k)
    assert not replayed and first["status"] == "queued"
    again, replayed = submit(journal, a, request_key=k)
    assert replayed and again == first
    with pytest.raises(HTTPException) as conflict:
        submit(journal, a, OTHER, request_key=k)
    assert conflict.value.status_code == 409
    # Same key in another tenant is an independent intent.
    other, replayed = submit(journal, b, request_key=k)
    assert not replayed and other["id"] != first["id"]
    with pytest.raises(HTTPException) as foreign:
        journal.get(other["id"], a)
    assert foreign.value.status_code == 404
    assert attempts(a) == 1 and attempts(b) == 1
    assert count("optimization_jobs") == 2
    assert count("optimization_job_requests", "request_key=?", (k,)) == 2


def test_unowned_local_scope_is_separate_from_tenants(journal):
    a = auth.create_organization("A")
    k = key()
    local, _ = submit(journal, None, request_key=k, usage=None)
    owned, replayed = submit(journal, a, request_key=k)
    assert not replayed and owned["id"] != local["id"]
    assert submit(journal, None, request_key=k, usage=None) == (local, True)


def test_concurrent_same_key_creates_one_job_and_one_charge(journal):
    a = auth.create_organization("A")
    k = key()
    barrier = threading.Barrier(8)

    def race(_):
        barrier.wait()
        return submit(journal, a, request_key=k)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(race, range(8)))
    assert len({snapshot["id"] for snapshot, _ in results}) == 1
    assert sum(not replayed for _, replayed in results) == 1
    assert attempts(a) == 1
    assert count("optimization_jobs", "organization_id=?", (a,)) == 1


def test_concurrent_distinct_keys_are_all_admitted(journal):
    a = auth.create_organization("A")
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda i: submit(journal, a, request_key=key(str(i))), range(6)))
    assert len({snapshot["id"] for snapshot, _ in results}) == 6
    assert attempts(a) == 6


def test_restart_resolves_original_job_including_interrupted(backend):
    a = auth.create_organization("A")
    first = job_journal.Journal()
    first.open()
    k_queued, k_running = key("q"), key("r")
    try:
        queued, _ = submit(first, a, request_key=k_queued)
        running, _ = submit(first, a, request_key=k_running)
        claimed = first.claim()
        assert claimed[0] == queued["id"]
    finally:
        first.close()
    second = job_journal.Journal()
    second.open()
    try:
        # FIFO: the first claimed job was running and is failed by recovery.
        snapshot, replayed = submit(second, a, request_key=k_queued)
        assert replayed and snapshot["id"] == queued["id"] and snapshot["status"] == "failed"
        snapshot, replayed = submit(second, a, request_key=k_running)
        assert replayed and snapshot["id"] == running["id"] and snapshot["status"] == "queued"
        assert attempts(a) == 2
        assert count("optimization_jobs", "organization_id=?", (a,)) == 2
    finally:
        second.close()


def test_pruned_job_is_gone_not_recreated_until_key_expiry(journal):
    a = auth.create_organization("A")
    k = key()
    original, _ = submit(journal, a, request_key=k)
    journal.claim()
    journal.finish(original["id"], error={"status_code": 503, "detail": "synthetic"})
    for _ in range(job_journal.MAX_FINISHED):
        job, _ = submit(journal, a, usage=None)
        journal.claim()
        journal.finish(job["id"], error={"status_code": 503, "detail": "synthetic"})
    assert count("optimization_jobs", "id=?", (original["id"],)) == 0
    for _ in range(2):  # deterministic on every retry
        with pytest.raises(HTTPException) as gone:
            submit(journal, a, request_key=k)
        assert gone.value.status_code == 410
    assert attempts(a) == 1
    # After the documented retention the key is free and is a new intent.
    with storage.connect() as db:
        db.execute("UPDATE optimization_job_requests SET expires_at=? WHERE request_key=?",
                   (int(time.time()) - 1, k))
    fresh, replayed = submit(journal, a, request_key=k)
    assert not replayed and fresh["id"] != original["id"]
    assert attempts(a) == 2


def test_expired_keys_are_purged_on_open(backend):
    a = auth.create_organization("A")
    first = job_journal.Journal()
    first.open()
    try:
        submit(first, a, request_key=key())
        with storage.connect() as db:
            db.execute("UPDATE optimization_job_requests SET expires_at=0")
    finally:
        first.close()
    second = job_journal.Journal()
    second.open()
    second.close()
    assert count("optimization_job_requests") == 0


def test_queue_full_charges_once_per_key_and_admits_retry(journal):
    a, b = auth.create_organization("A"), auth.create_organization("B")
    for _ in range(8):
        submit(journal, b, usage=None)
    k = key()
    for _ in range(2):
        with pytest.raises(HTTPException) as full:
            submit(journal, a, request_key=k)
        assert full.value.status_code == 503
    # Documented policy: a validated, rejected attempt counts, but only once
    # for the same idempotency key.
    assert attempts(a) == 1
    assert count("optimization_job_requests", "request_key=? AND job_id IS NULL", (k,)) == 1
    with pytest.raises(HTTPException) as conflict:
        submit(journal, a, OTHER, request_key=k)
    assert conflict.value.status_code == 409
    journal.claim()
    admitted, replayed = submit(journal, a, request_key=k)
    assert not replayed and admitted["status"] == "queued"
    assert submit(journal, a, request_key=k) == (admitted, True)
    assert attempts(a) == 1
    # Queue is full again (7 + the admitted job). Unkeyed rejections keep
    # the pre-22A policy: each attempt counts.
    for _ in range(2):
        with pytest.raises(HTTPException):
            submit(journal, a)
    assert attempts(a) == 3


def test_outstanding_limit_charges_once_per_key(journal):
    a = auth.create_organization("A")
    first, _ = submit(journal, a, request_key=key(), max_per_owner=1)
    k = key()
    for _ in range(2):
        with pytest.raises(HTTPException) as limited:
            submit(journal, a, request_key=k, max_per_owner=1)
        assert limited.value.status_code == 429
    assert attempts(a) == 2
    journal.cancel(first["id"], a)
    admitted, replayed = submit(journal, a, request_key=k, max_per_owner=1)
    assert not replayed and attempts(a) == 2


def test_allowance_and_plan_rejections_leave_no_key_or_charge(journal, monkeypatch):
    a = auth.create_organization("A")
    entitlements.set_plan(a, "starter")
    monkeypatch.setitem(entitlements.PLANS, "starter", entitlements.Plan(60, 5, 1))
    k = key()
    with pytest.raises(HTTPException) as plan:
        submit(journal, a, request_key=k, usage=(61, 1))
    assert plan.value.status_code == 403
    assert count("optimization_job_requests") == 0 and attempts(a) == 0
    submit(journal, a, request_key=key())
    with pytest.raises(HTTPException) as exhausted:
        submit(journal, a, request_key=k)
    assert exhausted.value.status_code == 429
    assert count("optimization_job_requests", "request_key=?", (k,)) == 0
    assert attempts(a) == 1


def test_failed_transaction_leaves_no_charge_key_or_job(journal, monkeypatch):
    a = auth.create_organization("A")
    existing, _ = submit(journal, a, usage=None)

    class Collide:
        hex = existing["id"]

    # A real database failure: primary key violation on the job insert,
    # after the charge and key record were written in the same transaction.
    k = key()
    with monkeypatch.context() as patch:
        patch.setattr(job_journal, "uuid4", lambda: Collide)
        with pytest.raises(Exception) as failure:
            submit(journal, a, request_key=k)
    assert not isinstance(failure.value, HTTPException)
    assert attempts(a) == 0
    assert count("optimization_job_requests") == 0
    assert count("optimization_jobs") == 1
    admitted, replayed = submit(journal, a, request_key=k)
    assert not replayed and attempts(a) == 1


def test_one_history_entry_for_replayed_success(journal):
    from app import db as history
    a = auth.create_organization("A")
    k = key()
    job, _ = submit(journal, a, request_key=k)
    claimed = journal.claim()
    result = {"initial_distance_km": 2.0, "optimized_distance_km": 1.0, "savings_percent": 50.0,
              "feasible": True, "routes": []}
    journal.finish(claimed[0], result)
    journal.finish(claimed[0], result)
    for _ in range(3):
        snapshot, replayed = submit(journal, a, request_key=k)
        assert replayed and snapshot["status"] == "succeeded" and snapshot["result"] == result
    assert len(history.list_runs(organization_id=a)) == 1
    assert attempts(a) == 1


def test_tenant_deletion_removes_keys(journal):
    from app.services import data_lifecycle
    assert ("optimization_job_requests", "organization_id=?") in data_lifecycle.TENANT_TABLES
    names = [table for table, _ in data_lifecycle.TENANT_TABLES]
    assert names.index("optimization_job_requests") < names.index("organizations")


# -- development memory mode -------------------------------------------------

@pytest.mark.asyncio
async def test_memory_mode_contract():
    manager = JobManager(max_running=1, max_queued=1)
    gate = asyncio.Event()
    charges = []

    async def execute():
        await gate.wait()
        return {"ok": True}

    async def persist(result):
        return None

    async def charge():
        charges.append(1)

    async def call(k, h="h1", owner="A"):
        return await manager.submit_request(execute, persist, organization_id=owner,
                                            request_key=k, request_hash=h, charge=charge)

    k = key()
    results = await asyncio.gather(*(call(k) for _ in range(5)))
    assert len({s["id"] for s, _ in results}) == 1 and sum(not r for _, r in results) == 1
    with pytest.raises(HTTPException) as conflict:
        await call(k, "h2")
    assert conflict.value.status_code == 409
    other, replayed = await call(k, owner="B")
    assert not replayed and other["id"] != results[0][0]["id"]
    full = key()
    for _ in range(2):
        with pytest.raises(HTTPException) as busy:
            await call(full)
        assert busy.value.status_code == 503
    assert len(charges) == 3
    gate.set()
    async with asyncio.timeout(5):
        while any(j.status not in TERMINAL for j in manager.jobs.values()):
            await asyncio.sleep(.01)
    admitted, replayed = await call(full)
    assert not replayed and len(charges) == 3
    manager.jobs.pop(results[0][0]["id"])
    with pytest.raises(HTTPException) as gone:
        await call(k)
    assert gone.value.status_code == 410
    await manager.close()


# -- HTTP API -------------------------------------------------------------------

@pytest.fixture
def api(tmp_path, monkeypatch, request):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("ROUTEPILOT_DEPLOYMENT_MODE", "development")
    monkeypatch.setenv("ROUTEPILOT_AUTH_MODE", "required")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE", "isolated")
    monkeypatch.setenv("ROUTEPILOT_JOB_STORE", request.param)
    monkeypatch.setenv("OSRM_BASE_URL", "")

    async def fail(*args, **kwargs):
        raise HTTPException(503, "synthetic runtime failure")

    from app.api import routes
    import app.main as main
    monkeypatch.setattr(routes, "_optimize", fail)
    monkeypatch.setattr(main, "_optimize", fail)
    return request.param


def bearer(owner, role="dispatcher"):
    _, token = auth.issue_key(auth.create_account(owner, role, role))
    return {"Authorization": "Bearer " + token}


PAYLOAD = {"depot": {"lat": 48.13, "lon": 11.57}, "vehicles": [{"id": "V1", "capacity": 30}],
           "orders": [{"id": "A", "lat": 48.14, "lon": 11.58, "demand": 4}],
           "solver_config": {"max_iterations": 2, "time_limit_seconds": 15}}


@pytest.mark.parametrize("api", ["memory", "durable"], indirect=True)
def test_api_contract(api):
    from app.main import app
    a, b = auth.create_organization("A"), auth.create_organization("B")
    ha, hb = bearer(a), bearer(b)
    path = "/api/v1/optimization-jobs"
    k = key()
    with TestClient(app) as client:
        for bad in ("short", "x" * 129, "bad key with spaces!"):
            r = client.post(path, json=PAYLOAD, headers={**ha, "Idempotency-Key": bad})
            assert r.status_code == 422
        assert attempts(a) == 0
        first = client.post(path, json=PAYLOAD, headers={**ha, "Idempotency-Key": k})
        assert first.status_code == 202, first.text
        assert "idempotent-replayed" not in first.headers
        # Same normalized request, different JSON key order and explicit defaults.
        reordered = {key_: PAYLOAD[key_] for key_ in reversed(list(PAYLOAD))}
        again = client.post(path, json=reordered, headers={**ha, "Idempotency-Key": k})
        assert again.status_code == 202 and again.headers["idempotent-replayed"] == "true"
        assert again.headers["cache-control"] == "no-store"
        assert again.json()["id"] == first.json()["id"]
        changed = {**PAYLOAD, "orders": [dict(PAYLOAD["orders"][0], demand=5)]}
        conflict = client.post(path, json=changed, headers={**ha, "Idempotency-Key": k})
        assert conflict.status_code == 409
        other = client.post(path, json=PAYLOAD, headers={**hb, "Idempotency-Key": k})
        assert other.status_code == 202 and other.json()["id"] != first.json()["id"]
        assert "idempotent-replayed" not in other.headers
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = client.get(path + "/" + first.json()["id"], headers=ha).json()["status"]
            if status in TERMINAL:
                break
            time.sleep(.05)
        assert status == "failed"
        final = client.post(path, json=PAYLOAD, headers={**ha, "Idempotency-Key": k})
        assert final.json()["id"] == first.json()["id"] and final.json()["status"] == "failed"
        assert len(client.get(path, headers=ha).json()) == 1
        assert attempts(a) == 1 and attempts(b) == 1
        # Unkeyed submissions keep their pre-22A behaviour.
        assert client.post(path, json=PAYLOAD, headers=ha).status_code == 202
        assert attempts(a) == 2


@pytest.mark.parametrize("api", ["memory", "durable"], indirect=True)
def test_api_concurrent_same_key(api):
    from app.main import app
    a = auth.create_organization("A")
    ha = {**bearer(a), "Idempotency-Key": key()}
    with TestClient(app) as client:
        barrier = threading.Barrier(6)

        def race(_):
            barrier.wait()
            return client.post("/api/v1/optimization-jobs", json=PAYLOAD, headers=ha)

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(race, range(6)))
        assert all(r.status_code == 202 for r in responses), [r.text for r in responses]
        assert len({r.json()["id"] for r in responses}) == 1
        assert sum("idempotent-replayed" not in r.headers for r in responses) == 1
        assert len(client.get("/api/v1/optimization-jobs", headers=ha).json()) == 1
    assert attempts(a) == 1


@pytest.mark.parametrize("api", ["durable"], indirect=True)
def test_api_replay_after_restart(api):
    from app.main import app
    a = auth.create_organization("A")
    ha = {**bearer(a), "Idempotency-Key": key()}
    with TestClient(app) as client:
        first = client.post("/api/v1/optimization-jobs", json=PAYLOAD, headers=ha).json()
    with TestClient(app) as client:
        again = client.post("/api/v1/optimization-jobs", json=PAYLOAD, headers=ha)
        assert again.status_code == 202 and again.headers["idempotent-replayed"] == "true"
        assert again.json()["id"] == first["id"]
        assert len(client.get("/api/v1/optimization-jobs", headers=ha).json()) == 1
    assert attempts(a) == 1


def test_durable_real_solver_single_history_entry(tmp_path, monkeypatch):
    from app.main import app
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "solver.db"))
    monkeypatch.setenv("ROUTEPILOT_JOB_STORE", "durable")
    monkeypatch.setenv("ROUTEPILOT_WORKER_MODE", "isolated")
    monkeypatch.delenv("OSRM_BASE_URL", raising=False)
    headers = {"Idempotency-Key": key()}
    path = "/api/v1/optimization-jobs"
    with TestClient(app) as client:
        job = client.post(path, json=PAYLOAD, headers=headers).json()
        deadline = time.monotonic() + 60
        while job["status"] not in TERMINAL and time.monotonic() < deadline:
            job = client.post(path, json=PAYLOAD, headers=headers).json()
            time.sleep(.1)
        assert job["status"] == "succeeded", job
        assert job["result"]["served_orders_count"] == 1
        assert len(client.get(path).json()) == 1
        assert len(client.get("/api/v1/runs").json()) == 1
