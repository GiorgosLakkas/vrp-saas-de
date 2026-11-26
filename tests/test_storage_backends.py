"""Database compatibility, legacy adoption and transactional storage contracts."""
from concurrent.futures import ThreadPoolExecutor
import os
import sqlite3
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pytest

from app import db
from app.services import storage


@pytest.fixture
def sqlite_path(monkeypatch, tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
    path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    return path


def test_legacy_sqlite_adoption_preserves_rows(sqlite_path):
    with sqlite3.connect(sqlite_path) as conn:
        conn.executescript("""
            CREATE TABLE fleet_profiles (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              name TEXT NOT NULL, depot_json TEXT NOT NULL,
              vehicles_json TEXT NOT NULL, solver_config_json TEXT NOT NULL,
              created_at TEXT NOT NULL
            );
            CREATE TABLE optimization_runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at TEXT NOT NULL, scenario_name TEXT NOT NULL,
              order_count INTEGER NOT NULL, initial_distance_km REAL NOT NULL,
              optimized_distance_km REAL NOT NULL, savings_percent REAL NOT NULL,
              feasible INTEGER NOT NULL, request_json TEXT NOT NULL,
              response_json TEXT NOT NULL
            );
            INSERT INTO fleet_profiles VALUES
              (17,'München','{}','[]','{}','2026-01-01');
            INSERT INTO optimization_runs VALUES
              (31,'2026-01-01','Original',1,10,8,20,1,
               '{"orders":[{"id":"A"}]}','{"routes":[]}');
        """)
    db.initialize_database()
    db.initialize_database()
    assert db.list_profiles()[0]["id"] == 17
    assert db.get_run(31)["request"] == {"orders": [{"id": "A"}]}
    assert db.add_profile("New", {}, [], {})["id"] > 17
    with sqlite3.connect(sqlite_path) as conn:
        assert conn.execute("SELECT version FROM routepilot_schema_migrations").fetchall() == [(v,) for v in range(1, storage.SCHEMA_VERSION+1)]


def test_newer_schema_rejected(sqlite_path):
    db.initialize_database()
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("INSERT INTO routepilot_schema_migrations VALUES (99)")
    with pytest.raises(RuntimeError, match="schema version"):
        db.list_profiles()


def test_incompatible_legacy_schema_not_stamped(sqlite_path):
    with sqlite3.connect(sqlite_path) as conn:
        conn.execute("CREATE TABLE fleet_profiles (id INTEGER PRIMARY KEY)")
    with pytest.raises(sqlite3.OperationalError):
        db.initialize_database()
    with sqlite3.connect(sqlite_path) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='routepilot_schema_migrations'").fetchone() is None


def test_invalid_database_url_never_falls_back(monkeypatch, sqlite_path):
    monkeypatch.setenv("ROUTEPILOT_DATABASE_URL", "sqlite:///wrong")
    with pytest.raises(ValueError, match="PostgreSQL"):
        db.initialize_database()
    assert not sqlite_path.exists()


@pytest.fixture(params=["sqlite", "postgres"])
def backend(request, monkeypatch, tmp_path):
    if request.param == "sqlite":
        monkeypatch.delenv("ROUTEPILOT_DATABASE_URL", raising=False)
        monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "contract.db"))
        yield
        return
    url = os.environ.get("ROUTEPILOT_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set ROUTEPILOT_TEST_POSTGRES_URL to a disposable PostgreSQL database")
    import psycopg
    from psycopg import sql
    # Unique test schema: never drop shared or application tables.
    schema = "routepilot_test_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        parts = urlsplit(url)
        params = [(key, value) for key, value in parse_qsl(parts.query) if key != "options"]
        params.append(("options", "-csearch_path=" + schema))
        scoped = urlunsplit(parts._replace(query=urlencode(params)))
        monkeypatch.setenv("ROUTEPILOT_DATABASE_URL", scoped)
        try:
            yield
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_production_session_cap_cross_backend(backend, monkeypatch):
    from app.services import auth
    from fastapi import HTTPException
    monkeypatch.setenv("ROUTEPILOT_DEPLOYMENT_MODE", "production")
    org = auth.create_organization("Session limit")
    account = auth.create_account(org, "Dispatcher", "dispatcher")
    _, token = auth.issue_key(account)
    sessions = []
    for _ in range(auth.MAX_SESSIONS_PER_KEY):
        session, _ = auth.create_session(token)
        sessions.append(session)
    with pytest.raises(HTTPException) as exc:
        auth.create_session(token)
    assert exc.value.status_code == 429
    auth.end_session(sessions[0])
    new_session, _ = auth.create_session(token)
    assert auth.session_actor(new_session).organization_id == org


def test_cross_backend_crud_retention_and_concurrent_writes(backend):
    # Concurrent initialization on an empty schema is part of the contract.
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: db.initialize_database(), range(4)))
    item = db.add_profile("München", {"name": "Depot"}, [{"id": "V"}], {"limit": 5})
    assert db.list_profiles() == [item]
    assert db.remove_profile(item["id"])
    assert not db.remove_profile(item["id"])
    request = {"orders": [{"id": "A"}]}
    result = {"initial_distance_km": 10.125, "optimized_distance_km": 7.125,
              "savings_percent": 30.0, "feasible": True, "routes": []}
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda n: db.add_run(str(n), request, result), range(30)))
    assert len(set(ids)) == 30
    summaries = db.list_runs()
    assert [row["id"] for row in summaries] == sorted(ids, reverse=True)[:25]
    assert db.get_run(max(ids))["response"] == result
    assert db.get_run(min(ids)) is None


def test_transaction_rolls_back_on_exception(backend):
    with pytest.raises(RuntimeError, match="abort"):
        with storage.connect() as conn:
            conn.insert_id(
                "INSERT INTO fleet_profiles (name,depot_json,vehicles_json,solver_config_json,created_at) VALUES (?,?,?,?,?)",
                ("rollback", "{}", "[]", "{}", "2026-01-01"),
            )
            raise RuntimeError("abort")
    assert db.list_profiles() == []


def test_organization_scope_and_credentials_cross_backend(backend):
    from app.services.auth import (
        create_organization, create_account, issue_key, authenticate, revoke_key,
    )
    a = create_organization("A")
    b = create_organization("B")
    account = create_account(a, "Dispatcher", "dispatcher")
    key_id, token = issue_key(account)
    actor = authenticate(token)
    assert actor.organization_id == a
    assert actor.account_id == account
    assert actor.role == "dispatcher"
    with storage.connect() as conn:
        row = conn.execute("SELECT token_digest FROM access_keys WHERE id=?", (key_id,)).fetchone()
        assert row["token_digest"] != token
    legacy = db.add_profile("Legacy", {}, [], {})
    pa = db.add_profile("A", {}, [], {}, organization_id=a)
    pb = db.add_profile("B", {}, [], {}, organization_id=b)
    assert db.list_profiles() == [legacy]
    assert db.list_profiles(a) == [pa]
    assert db.list_profiles(b) == [pb]
    assert not db.remove_profile(pa["id"], b)
    assert not db.remove_profile(pa["id"])
    request = {"orders": [{"id": "A"}]}
    response = {"initial_distance_km": 10, "optimized_distance_km": 8,
                "savings_percent": 20, "feasible": True, "routes": []}
    rb = db.add_run("B", request, response, organization_id=b)
    for i in range(26):
        db.add_run(str(i), request, response, organization_id=a)
    assert len(db.list_runs(a)) == 25
    assert len(db.list_runs(b)) == 1
    assert db.get_run(rb, a) is None
    assert db.get_run(rb) is None
    assert db.get_run(rb, b)["response"] == response
    assert revoke_key(key_id)
    assert authenticate(token) is None


def test_browser_session_cross_backend(backend):
    from app.services import auth
    org = auth.create_organization('Browser')
    account = auth.create_account(org, 'Dispatcher', 'dispatcher')
    key, token = auth.issue_key(account)
    session, lifetime = auth.create_session(token)
    assert 0 < lifetime <= auth.SESSION_SECONDS
    assert auth.session_actor(session).organization_id == org
    auth.end_session(session)
    assert auth.session_actor(session) is None
    session, _ = auth.create_session(token)
    auth.revoke_key(key)
    assert auth.session_actor(session) is None


def test_company_administration_cross_backend(backend):
    from app.services import auth, company
    from fastapi import HTTPException
    org = auth.create_organization("A")
    other = auth.create_organization("B")
    actor = auth.Principal(org, auth.create_account(org,"Admin","admin"),"admin")
    outsider = auth.Principal(other, auth.create_account(other,"Admin","admin"),"admin")
    member = company.create_member(actor,"Dispatch","dispatcher",7)
    account_id = member["account_id"]
    assert auth.authenticate(member["token"]).organization_id == org
    session, _ = auth.create_session(member["token"])
    with pytest.raises(HTTPException) as exc:
        company.disable_member(outsider,account_id)
    assert exc.value.status_code == 404
    company.change_role(actor,account_id,"viewer")
    assert auth.session_actor(session).role == "viewer"
    for _ in range(4):
        company.issue_member_key(actor,account_id,1)
    with pytest.raises(HTTPException) as exc:
        company.issue_member_key(actor,account_id,1)
    assert exc.value.status_code == 409
    company.disable_member(actor,account_id)
    assert auth.authenticate(member["token"]) is None
    assert auth.session_actor(session) is None
    assert len(company.list_audit(actor)) == 7
    assert company.list_audit(outsider) == []
    assert all("token" not in key for m in company.list_members(actor) for key in m["keys"])


def test_planning_drafts_cross_backend_and_concurrent_revision(backend):
    from app.services import auth, planning
    from fastapi import HTTPException
    org = auth.create_organization("Planning A")
    other = auth.create_organization("Planning B")
    draft = {"depot": {"lat": 48.135, "lon": 11.582}, "vehicles": [], "orders": []}
    item = planning.create_scenario(org, "Plan", draft)
    assert planning.get_scenario(org, item["id"])["scenario"] == draft
    assert planning.list_scenarios(other) == []
    assert planning.list_scenarios(None) == []

    def update(n):
        try:
            return planning.update_scenario(org, item["id"], 1, str(n), draft)["revision"]
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(update, range(2))) == [2, 409]
    with pytest.raises(HTTPException) as exc:
        planning.delete_scenario(other, item["id"], 2)
    assert exc.value.status_code == 404
    planning.delete_scenario(org, item["id"], 2)
    assert planning.list_scenarios(org) == []


def test_business_insights_cross_backend(backend):
    from app.services import auth, insights, planning
    a = auth.create_organization("Metrics A")
    b = auth.create_organization("Metrics B")
    request = {"orders": [{"id":"A"}]}
    response = {"feasible":True,"served_routes_feasible":True,
                "served_orders_count":1,"unassigned_orders_count":0,"unassigned_orders":[],
                "initial_distance_km":10,"optimized_distance_km":8,"served_distance_km":8,
                "savings_percent":20,"matrix_source":"osrm","solve_time_ms":10}
    for i in range(27):
        db.add_run(str(i), request, response, organization_id=a)
    db.add_run("Other", request, {**response,"matrix_source":"fallback"}, organization_id=b)
    planning.create_scenario(a,"Draft",{"orders":[]})
    data = insights.overview(a)
    assert data["attempts"] == 25
    assert data["matrix_groups"]["osrm"]["distance_change_km"] == 50
    assert data["matrix_groups"]["fallback"]["count"] == 0
    assert data["saved_scenarios"] == 1
    assert insights.overview(b)["matrix_groups"]["fallback"]["count"] == 1
    assert insights.overview(None)["attempts"] == 0


def test_durable_job_recovery_and_atomic_history_cross_backend(backend):
    from app.services import auth, job_journal
    from fastapi import HTTPException
    org = auth.create_organization("Jobs A")
    other = auth.create_organization("Jobs B")
    request = {"depot":{"lat":48.135,"lon":11.582},"orders":[{"id":"A"}]}
    result = {"initial_distance_km":10,"optimized_distance_km":8,
              "savings_percent":20,"feasible":True,"routes":[]}
    first = job_journal.Journal()
    first.open()
    try:
        running = first.submit(org,request)
        assert first.claim()[0] == running["id"]
        queued = first.submit(org,request)
        cancelled = first.submit(other,request)
        assert first.cancel(cancelled["id"],other)["status"] == "cancelled"
        with pytest.raises(HTTPException) as exc:
            first.get(queued["id"],other)
        assert exc.value.status_code == 404
        with pytest.raises(RuntimeError, match="Another durable"):
            job_journal.Journal().open()
    finally:
        first.close()
    second = job_journal.Journal()
    second.open()
    try:
        assert second.get(running["id"],org)["status"] == "failed"
        assert second.get(queued["id"],org)["status"] == "queued"
        assert second.claim()[0] == queued["id"]
        with pytest.raises(RuntimeError, match="lost ownership"):
            first.finish(queued["id"],result)
        # Invalid history data rolls back both the terminal result and history.
        with pytest.raises(KeyError):
            second.finish(queued["id"],{"feasible":True})
        assert db.list_runs(org) == []
        assert second.get(queued["id"],org)["status"] == "running"
        second.finish(queued["id"],result)
        second.finish(queued["id"],result)
        assert second.get(queued["id"],org)["result"] == result
        assert len(db.list_runs(org)) == 1
        assert db.list_runs(other) == []
        assert [x["id"] for x in second.list(other)] == [cancelled["id"]]
        assert all("result" not in x for x in second.list(org))
        # Cancellation before completion suppresses history even if a result arrives.
        race = second.submit(org,request)
        assert second.claim()[0] == race["id"]
        assert second.cancel(race["id"],org)["status"] == "cancelling"
        second.finish(race["id"],result)
        assert second.get(race["id"],org)["status"] == "cancelled"
        assert len(db.list_runs(org)) == 1
    finally:
        second.close()
    third = job_journal.Journal()
    third.open()
    try:
        assert third.get(queued["id"],org)["status"] == "succeeded"
        assert len(db.list_runs(org)) == 1
    finally:
        third.close()


def test_compute_allowance_atomic_across_backends(backend, monkeypatch):
    from app.services import auth, entitlements
    from fastapi import HTTPException

    a=auth.create_organization("Quota A")
    b=auth.create_organization("Quota B")
    assert entitlements.overview(a)["plan"]=="pilot"
    entitlements.set_plan(a,"starter")
    monkeypatch.setitem(entitlements.PLANS,"starter",entitlements.Plan(60,5,3))
    monkeypatch.setattr(entitlements,"period",lambda:"2026-11")
    with pytest.raises(HTTPException) as rejected:
        entitlements.reserve(a,61,1,"optimization")
    assert rejected.value.status_code==403
    with pytest.raises(HTTPException) as rejected:
        entitlements.reserve(a,1,6,"evaluation")
    assert rejected.value.status_code==403
    assert entitlements.overview(a)["remaining_attempts"]==3

    def attempt(i):
        try:
            entitlements.reserve(a,60,5,"evaluation" if i%2 else "optimization")
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sorted(pool.map(attempt,range(8)))==[200]*3+[429]*5
    used=entitlements.overview(a)
    assert used["optimization_attempts"]+used["evaluation_attempts"]==3
    assert used["remaining_attempts"]==0
    assert entitlements.overview(b)["optimization_attempts"]==0
    entitlements.set_plan(a,"growth")
    assert entitlements.overview(a)["remaining_attempts"]==597
    entitlements.set_plan(a,"starter")
    assert entitlements.overview(a)["remaining_attempts"]==0
    monkeypatch.setattr(entitlements,"period",lambda:"2026-12")
    assert entitlements.overview(a)["remaining_attempts"]==3
    entitlements.reserve(a,1,1,"evaluation")
    assert entitlements.overview(a)["evaluation_attempts"]==1
    monkeypatch.setattr(entitlements,"period",lambda:"2026-11")
    assert entitlements.overview(a)["remaining_attempts"]==0
    assert entitlements.overview(None)["monthly_attempts"] is None
