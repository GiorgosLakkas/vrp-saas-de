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


def test_platform_operator_lifecycle_cross_backend(backend):
    from app.services import auth, company, entitlements, job_journal, platform_admin as operator
    from fastapi import HTTPException
    label="test-operator"
    a=operator.onboard("Alpha","Owner",plan="starter",operator_label=label)
    b=operator.onboard("Beta","Owner",operator_label=label)
    owner=a["organization_id"]
    actor=auth.authenticate(a["token"])
    session,_=auth.create_session(a["token"])
    member=company.create_member(actor,"Dispatcher","dispatcher",7)
    member_session,_=auth.create_session(member["token"])
    entitlements.reserve(owner,2,1,"optimization")
    entitlements.set_plan(owner,"growth",operator_label=label)
    assert operator.detail(owner)["usage"]["remaining_attempts"]==599
    assert "token" not in str(operator.detail(owner))
    assert a["token"] not in str(operator.audit_log(owner))
    page=operator.list_companies(limit=1)
    second=operator.list_companies(after=page["next_after"],limit=1)
    assert {page["companies"][0]["id"],second["companies"][0]["id"]}=={owner,b["organization_id"]}
    assert second["next_after"] is None
    with pytest.raises(HTTPException) as error:
        operator.disable_account(owner,b["account_id"],operator_label=label)
    assert error.value.status_code==404
    with pytest.raises(HTTPException):
        operator.revoke_account_key(owner,a["account_id"],b["key_id"],operator_label=label)
    journal=job_journal.Journal()
    journal.open()
    try:
        request={"orders":[{"id":"A"}],"depot":{}}
        running=journal.submit(owner,request)
        assert journal.claim()[0]==running["id"]
        queued=journal.submit(owner,request)
        other=journal.submit(b["organization_id"],request)
        assert operator.set_active(owner,False,operator_label=label)=={"active":False,"cancelled_queued":1}
        assert journal.get(queued["id"],owner)["status"]=="cancelled"
        assert journal.get(running["id"],owner)["status"]=="running"
        assert journal.get(other["id"],b["organization_id"])["status"]=="queued"
        for attempt in (
            lambda:journal.submit(owner,request),
            lambda:entitlements.reserve(owner,1,1,"optimization"),
            lambda:company.create_member(actor,"New","viewer",1),
            lambda:auth.issue_key(a["account_id"]),
            lambda:operator.issue_account_key(owner,a["account_id"],operator_label=label),
        ):
            with pytest.raises(HTTPException) as exc:
                attempt()
            assert exc.value.status_code==403
        assert auth.authenticate(a["token"]) is None
        assert auth.authenticate(member["token"]) is None
        assert auth.create_session(a["token"]) is None
        assert auth.session_actor(session) is None
        assert auth.session_actor(member_session) is None
        assert auth.authenticate(b["token"]) is not None
        operator.set_active(owner,True,operator_label=label)
        assert auth.authenticate(a["token"]) is None
        assert auth.session_actor(session) is None
        fresh=operator.issue_account_key(owner,a["account_id"],operator_label=label)
        assert auth.authenticate(fresh["token"]).organization_id==owner
        new_session,_=auth.create_session(fresh["token"])
        operator.revoke_account_key(owner,a["account_id"],fresh["key_id"],operator_label=label)
        assert auth.session_actor(new_session) is None
        replacement=operator.provision_account(owner,"Replacement",operator_label=label)
        assert auth.authenticate(replacement["token"]).role=="admin"
        operator.disable_account(owner,replacement["account_id"],operator_label=label)
        assert auth.authenticate(replacement["token"]) is None
        assert entitlements.overview(owner)["optimization_attempts"]==1
        assert {"company_created","plan_changed","company_suspended","company_resumed",
                "account_disabled","key_issued","key_revoked"} <= {r["action"] for r in operator.audit_log(owner)}
    finally:
        journal.close()


def test_operator_onboarding_is_atomic_on_invalid_input(backend):
    from app.services import platform_admin as operator
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        operator.onboard("Invalid","Owner",days=0,operator_label="test")
    with pytest.raises(ValueError):
        operator.onboard("Invalid","Owner",operator_label="")
    assert operator.list_companies()["companies"]==[]


def test_tenant_data_lifecycle_cross_backend(backend,tmp_path):
    import json
    import stat
    from fastapi import HTTPException
    from app.services import auth, company, entitlements, job_journal, planning, data_lifecycle as privacy
    from app.services import platform_admin as operator

    a=operator.onboard("Alpha private","Admin A",operator_label="operator-private")
    b=operator.onboard("Beta private","Admin B",operator_label="operator-private")
    owner,other=a["organization_id"],b["organization_id"]
    actor=auth.authenticate(a["token"])
    member=company.create_member(actor,"Member A","dispatcher",7)
    session,_=auth.create_session(a["token"])
    auth.create_session(b["token"])
    entitlements.reserve(owner,2,1,"optimization")
    entitlements.reserve(other,1,1,"evaluation")
    draft={"depot":{"address":"ALPHA-ADDRESS"},"orders":[],"vehicles":[]}
    for org,name in ((owner,"ALPHA"),(other,"BETA"),(None,"LOCAL")):
        db.add_profile(name,{"address":name},[],{},organization_id=org)
        planning.create_scenario(org,name,draft if org==owner else {"depot":{"address":name}})
    request={"depot":{"address":"ALPHA-ADDRESS"},"orders":[{"id":"A"}]}
    result={"initial_distance_km":10,"optimized_distance_km":8,
            "savings_percent":20,"feasible":True,"routes":[]}
    old=db.add_run("ALPHA old",request,result,organization_id=owner)
    recent=db.add_run("ALPHA recent",request,result,organization_id=owner)
    bad=db.add_run("ALPHA malformed",request,result,organization_id=owner)
    other_run=db.add_run("BETA",{"orders":[{"id":"B"}]},result,organization_id=other)
    local=db.add_run("LOCAL",{"orders":[]},result)
    journal=job_journal.Journal()
    journal.open()
    try:
        finished=journal.submit(owner,request)
        assert journal.claim()[0]==finished["id"]
        journal.finish(finished["id"],result)
        waiting=journal.submit(owner,request)
        other_job=journal.submit(other,{"orders":[{"id":"B"}]})
        with storage.connect() as conn:
            conn.execute("UPDATE optimization_runs SET created_at=? WHERE id IN (?,?,?,?)",
                         ("2020-01-01T12:00:00+00:00",old,other_run,local,recent))
            conn.execute("UPDATE optimization_runs SET created_at=? WHERE id=?",
                         ("2020-01-02T00:00:00+00:00",recent))
            conn.execute("UPDATE optimization_runs SET created_at=? WHERE id=?",
                         ("not-a-date",bad))
            conn.execute("UPDATE optimization_jobs SET finished_at=? WHERE id=?",
                         ("2020-01-01T12:00:00.123456+00:00",finished["id"]))
        info=privacy.inspect(owner)
        assert info["active"] and info["outstanding_durable_jobs"]==1
        assert info["row_counts"]["accounts"]==2
        assert info["row_counts"]["browser_sessions"]==1
        path=tmp_path/"export.json"
        privacy.export_company(owner,path)
        raw=path.read_text()
        data=json.loads(raw)
        assert data["organization"]["id"]==owner
        assert data["format_version"]==1
        assert len(data["accounts"])==2 and len(data["optimization_jobs"])==2
        assert len(data["company_audit"])==1
        assert data["planning_scenarios"][0]["payload"]==draft
        assert all("request" in r and "response" in r for r in data["optimization_runs"])
        for private in (a["token"],b["token"],member["token"],auth.digest(a["token"]),
                        auth.digest(session),session,other,"BETA","LOCAL","operator-private"):
            assert private not in raw
        assert "token_digest" not in raw and "browser_sessions" not in data and "platform_audit" not in data
        if os.name=="posix":
            assert stat.S_IMODE(path.stat().st_mode)==0o600
        with pytest.raises(FileExistsError):
            privacy.export_company(owner,path)
        assert path.read_text()==raw
        preview=privacy.retention(owner,"2020-01-02")
        assert preview["eligible"]=={"optimization_runs":1,"optimization_jobs":1,"dispatches":0}
        assert db.get_run(old,owner)
        with pytest.raises(RuntimeError,match="supervisor is active"):
            privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
        with pytest.raises(RuntimeError,match="supervisor is active"):
            privacy.erase_company(owner,confirm=owner,offline=True)
    finally:
        journal.close()

    with pytest.raises(ValueError):
        privacy.retention(owner,"2020-01-02",apply=True,confirm=other,offline=True,operator_label="test")
    with pytest.raises(ValueError):
        privacy.erase_company(owner,confirm=owner,offline=False)
    with pytest.raises(HTTPException) as active:
        privacy.erase_company(owner,confirm=owner,offline=True)
    assert active.value.status_code==409
    applied=privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    assert applied["deleted"]=={"optimization_runs":1,"optimization_jobs":1,"dispatches":0}
    assert db.get_run(old,owner) is None
    assert db.get_run(recent,owner) and db.get_run(bad,owner)
    assert db.get_run(other_run,other) and db.get_run(local)
    assert len(planning.list_scenarios(owner))==1
    assert entitlements.overview(owner)["optimization_attempts"]==1
    assert privacy.inspect(owner)["outstanding_durable_jobs"]==1

    operator.set_active(owner,False,operator_label="test")
    # A stale unfinished row must block deletion even when the supervisor is offline.
    with storage.connect() as conn:
        conn.execute("UPDATE optimization_jobs SET status='running',finished_at=NULL WHERE id=?",(waiting["id"],))
    with pytest.raises(HTTPException,match="Outstanding"):
        privacy.erase_company(owner,confirm=owner,offline=True)
    with storage.connect() as conn:
        conn.execute("UPDATE optimization_jobs SET status='cancelled',finished_at=? WHERE id=?",
                     ("2020-01-03T00:00:00+00:00",waiting["id"]))
    before=privacy.inspect(owner)["row_counts"]
    with pytest.raises(RuntimeError,match="still exists"):
        privacy.verify_erased(owner)
    other_before=privacy.inspect(other)["row_counts"]
    receipt=privacy.erase_company(owner,confirm=owner,offline=True)
    assert receipt["deleted_rows"]==before
    assert receipt["deleted_rows"]["organizations"]==1
    assert receipt["scope"]=="configured application database only"
    assert privacy.verify_erased(owner)["absent"] is True
    with pytest.raises(RuntimeError,match="still exists"):
        privacy.verify_erased(other)
    with pytest.raises(HTTPException) as missing:
        privacy.inspect(owner)
    assert missing.value.status_code==404
    assert auth.authenticate(a["token"]) is None
    assert auth.authenticate(b["token"]) is not None
    assert privacy.inspect(other)["row_counts"]==other_before
    assert db.get_run(local) and len(db.list_profiles())==1
    assert len(planning.list_scenarios(None))==1
    with storage.connect() as conn:
        assert all(v==0 for v in privacy._counts(conn,owner).values())


def test_tenant_erasure_rolls_back_on_unexpected_fk(backend):
    from app.services import data_lifecycle as privacy, platform_admin as operator
    a=operator.onboard("Protected","Admin",operator_label="test")
    owner=a["organization_id"]
    operator.set_active(owner,False,operator_label="test")
    with storage.connect() as conn:
        conn.execute("CREATE TABLE unexpected_reference (owner TEXT REFERENCES organizations(id))")
        conn.execute("INSERT INTO unexpected_reference(owner) VALUES (?)",(owner,))
    before=privacy.inspect(owner)["row_counts"]
    with pytest.raises(Exception):
        privacy.erase_company(owner,confirm=owner,offline=True)
    assert privacy.inspect(owner)["row_counts"]==before


def test_weekly_template_cross_backend(backend):
    from datetime import date
    from fastapi import HTTPException
    from app.services import auth, planning
    org = auth.create_organization("Weekly A")
    other = auth.create_organization("Weekly B")
    item = planning.create_scenario(org,"Weekly",{"orders":[{"id":"A"},{"id":"B"}]})
    result = planning.set_weekly_schedule(org,item["id"],1,{"A":[0],"B":[1]})
    assert result["revision"] == 2
    assert planning.get_scenario(org,item["id"]) == result
    with pytest.raises(HTTPException) as exc:
        planning.set_weekly_schedule(org,item["id"],1,{})
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        planning.preview_delivery_date(other,item["id"],2,date(2026,11,30))
    assert exc.value.status_code == 404
    preview=planning.preview_delivery_date(org,item["id"],2,date(2026,11,30))
    assert preview["scenario"]["orders"] == [{"id":"A"}]
    assert len(planning.list_scenarios(org)) == 1
    planning.delete_scenario(org,item["id"],2)
    assert not planning.list_scenarios(org)


def test_dispatch_cross_backend(backend,tmp_path):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from app.api.dispatch import DispatchRelease
    from app.services import auth, dispatch, data_lifecycle as privacy
    from test_dispatch import seed
    owner=auth.create_organization("Dispatch company")
    account=auth.create_account(owner,"Dispatcher","dispatcher")
    actor=auth.Principal(owner,account,"dispatcher")
    command,payload,response=seed(owner)
    body=DispatchRelease.model_validate(command)
    with ThreadPoolExecutor(max_workers=4) as pool:
        items=list(pool.map(lambda _:dispatch.release(actor,body),range(4)))
    assert len({item["id"] for item in items})==1
    item=items[0]
    assert dispatch.get_release(actor,item["id"])==item
    for i in range(db.MAX_RUN_HISTORY+1):
        db.add_run("Later",payload,response,organization_id=owner)
    assert db.get_run(command["source_run_id"],owner) is None
    assert dispatch.get_release(actor,item["id"])==item
    other=auth.create_organization("Other")
    other_actor=auth.Principal(other,auth.create_account(other,"Dispatcher","dispatcher"),"dispatcher")
    assert dispatch.list_releases(other_actor)==[]
    with pytest.raises(HTTPException) as exc:
        dispatch.get_release(other_actor,item["id"])
    assert exc.value.status_code==404
    path=tmp_path/"dispatch-export.json"
    privacy.export_company(owner,path)
    exported=json.loads(path.read_text())["dispatches"]
    assert exported[0]["snapshot"]==item["snapshot"]
    assert "request_key" not in exported[0] and "request_hash" not in exported[0]
    assert privacy.inspect(owner)["row_counts"]["dispatches"]==1
    cancelled=dispatch.cancel(actor,item["id"],1)
    assert cancelled["snapshot"]==item["snapshot"]
    with storage.connect() as conn:
        conn.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",item["id"]))
    assert privacy.retention(owner,"2020-01-02")["eligible"]["dispatches"]==1
    assert privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")["deleted"]["dispatches"]==1
    assert dispatch.list_releases(actor)==[]


def test_driver_assignments_cross_backend(backend,tmp_path):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from app.api.dispatch import DispatchRelease
    from app.services import auth, dispatch, drivers, data_lifecycle as privacy, platform_admin
    from test_dispatch import seed
    owner=auth.create_organization("Driver company")
    admin=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(admin,"Driver")
    issued=drivers.issue_credential(admin,driver["id"],7)
    digest=auth.digest(issued["token"])
    command,_,_=seed(owner)
    release=dispatch.release(admin,DispatchRelease.model_validate(command))
    with ThreadPoolExecutor(max_workers=4) as pool:
        assignments=list(pool.map(lambda _:drivers.assign(admin,release["id"],"V1",driver["id"],1),range(4)))
    assert len({a["id"] for a in assignments})==1
    item=assignments[0]
    assert drivers.driver_route(digest,item["id"])["route"]["stop_ids"]==["A"]
    path=tmp_path/"driver-export.json"
    privacy.export_company(owner,path)
    raw=path.read_text()
    assert issued["token"] not in raw and digest not in raw
    data=json.loads(raw)
    assert data["drivers"][0]["id"]==driver["id"]
    assert data["driver_assignments"][0]["id"]==item["id"]
    dispatch.cancel(admin,release["id"],1)
    with storage.connect() as conn:
        conn.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",release["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    counts=privacy.inspect(owner)["row_counts"]
    assert counts["driver_assignments"]==0 and counts["drivers"]==1
    platform_admin.set_active(owner,False,operator_label="test")
    receipt=privacy.erase_company(owner,confirm=owner,offline=True)
    assert receipt["deleted_rows"]["drivers"]==1
    assert privacy.verify_erased(owner)["absent"]


def test_driver_sessions_cross_backend(backend,tmp_path):
    from app.services import auth,drivers,data_lifecycle as privacy,platform_admin
    from fastapi import HTTPException
    owner=auth.create_organization("Driver sessions")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(actor,"Driver")
    secret=drivers.issue_credential(actor,driver["id"],1)["token"]
    session,_=drivers.create_session(secret)
    access=drivers.SessionAccess(auth.digest(session))
    assert drivers.driver_routes(access)["driver"]["id"]==driver["id"]
    path=tmp_path/"sessions-export.json"
    privacy.export_company(owner,path)
    raw=path.read_text()
    assert session not in raw and auth.digest(session) not in raw and "driver_sessions" not in raw
    assert privacy.inspect(owner)["row_counts"]["driver_sessions"]==1
    drivers.issue_credential(actor,driver["id"],1)
    with pytest.raises(HTTPException) as exc:
        drivers.driver_routes(access)
    assert exc.value.status_code==401
    assert privacy.inspect(owner)["row_counts"]["driver_sessions"]==0
    platform_admin.set_active(owner,False,operator_label="test")
    assert privacy.erase_company(owner,confirm=owner,offline=True)["deleted_rows"]["drivers"]==1


def test_execution_cross_backend(backend,tmp_path):
    import json
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent
    from app.services import auth,dispatch,drivers,execution,data_lifecycle as privacy,platform_admin
    from test_dispatch import seed
    owner=auth.create_organization("Execution company")
    admin=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(admin,"Driver")
    digest=auth.digest(drivers.issue_credential(admin,driver["id"],7)["token"])
    command,_,_=seed(owner)
    release=dispatch.release(admin,DispatchRelease.model_validate(command))
    assignment=drivers.assign(admin,release["id"],"V1",driver["id"],1)
    arrived=DeliveryEvent(stop_sequence=1,expected_version=0,status="arrived",request_key="concurrent-event-001")
    with ThreadPoolExecutor(max_workers=4) as pool:
        events=list(pool.map(lambda _:execution.report(digest,assignment["id"],arrived),range(4)))
    assert len({e["id"] for e in events})==1
    def finish(i):
        body=DeliveryEvent(stop_sequence=1,expected_version=1,status="delivered" if i==0 else "skipped",
                           reason=None if i==0 else "other",request_key="concurrent-event-00"+str(i+2))
        try:
            return execution.report(digest,assignment["id"],body)["status"]
        except HTTPException as exc:
            assert exc.status_code==409
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes=list(pool.map(finish,range(2)))
    assert outcomes.count("conflict")==1
    progress=execution.company_progress(admin,release["id"])
    assert len(progress["events"])==2 and progress["all_resolved"]
    assert execution.driver_progress(digest,assignment["id"])["stops"][0]["version"]==2
    path=tmp_path/"execution-export.json"
    privacy.export_company(owner,path)
    data=json.loads(path.read_text())
    assert len(data["delivery_events"])==2
    assert all("request_key" not in row for row in data["delivery_events"])
    assert privacy.inspect(owner)["row_counts"]["delivery_events"]==2
    dispatch.cancel(admin,release["id"],1)
    with storage.connect() as conn:
        conn.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",release["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    assert privacy.inspect(owner)["row_counts"]["delivery_events"]==0
    platform_admin.set_active(owner,False,operator_label="test")
    assert privacy.erase_company(owner,confirm=owner,offline=True)["deleted_rows"]["drivers"]==1


@pytest.mark.parametrize("cutoff",["cancel","unassign","rotate","suspend"])
def test_execution_write_race_cross_backend(backend,cutoff):
    from threading import Barrier
    from fastapi import HTTPException
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent
    from app.services import auth,dispatch,drivers,execution,platform_admin
    from test_dispatch import seed
    owner=auth.create_organization("Execution race")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(actor,"Driver")
    digest=auth.digest(drivers.issue_credential(actor,driver["id"],1)["token"])
    command,_,_=seed(owner)
    release=dispatch.release(actor,DispatchRelease.model_validate(command))
    assignment=drivers.assign(actor,release["id"],"V1",driver["id"],1)
    body=DeliveryEvent(stop_sequence=1,expected_version=0,status="delivered",
                       request_key="race-event-key-0001")
    barrier=Barrier(2)
    def report():
        barrier.wait(timeout=10)
        try:
            return execution.report(digest,assignment["id"],body)["status"]
        except HTTPException as exc:
            assert exc.status_code in (401,403,404)
            return "blocked"
    def revoke():
        barrier.wait(timeout=10)
        if cutoff=="cancel":
            dispatch.cancel(actor,release["id"],1)
        elif cutoff=="unassign":
            drivers.unassign(actor,release["id"],assignment["id"])
        elif cutoff=="rotate":
            drivers.issue_credential(actor,driver["id"],1)
        else:
            platform_admin.set_active(owner,False,operator_label="race-test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(report)
        second=pool.submit(revoke)
        outcome=first.result(timeout=20)
        second.result(timeout=20)
    if cutoff=="suspend":
        platform_admin.set_active(owner,True,operator_label="race-test")
    overview=execution.company_progress(actor,release["id"])
    assert overview["counts"]["delivered"]==int(outcome=="delivered")
    assert len(overview["events"])==int(outcome=="delivered")
    with pytest.raises(HTTPException) as exc:
        execution.report(digest,assignment["id"],body)
    assert exc.value.status_code in (401,403,404)
    assert execution.company_progress(actor,release["id"])==overview


def test_exception_decisions_cross_backend(backend,tmp_path):
    import json
    from fastapi import HTTPException
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent
    from app.services import auth,dispatch,drivers,execution,exception_review,data_lifecycle as privacy,platform_admin
    from test_dispatch import seed
    owner=auth.create_organization("Exception company")
    admin=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(admin,"Driver")
    digest=auth.digest(drivers.issue_credential(admin,driver["id"],7)["token"])
    command,_,_=seed(owner)
    release=dispatch.release(admin,DispatchRelease.model_validate(command))
    assignment=drivers.assign(admin,release["id"],"V1",driver["id"],1)
    event=execution.report(digest,assignment["id"],DeliveryEvent(
        stop_sequence=1,expected_version=0,status="failed",reason="other",request_key="exception-event-001"))
    def decide(action):
        try:
            return exception_review.record(admin,release["id"],event["id"],action)
        except HTTPException as exc:
            assert exc.status_code==409
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(decide,["retry_planned","closed_no_retry"]))
    assert sum(item is None for item in results)==1
    winner=next(item for item in results if item is not None)
    assert decide(winner["action"])==winner
    assert execution.company_progress(admin,release["id"],include_decisions=True)["exception_decisions"]==[winner]
    path=tmp_path/"exception-export.json"
    privacy.export_company(owner,path)
    assert json.loads(path.read_text())["delivery_exception_decisions"]==[winner]
    assert privacy.inspect(owner)["row_counts"]["delivery_exception_decisions"]==1
    dispatch.cancel(admin,release["id"],1)
    with storage.connect() as conn:
        conn.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",release["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    assert privacy.inspect(owner)["row_counts"]["delivery_exception_decisions"]==0
    platform_admin.set_active(owner,False,operator_label="test")
    assert privacy.erase_company(owner,confirm=owner,offline=True)["deleted_rows"]["drivers"]==1


def test_customer_directory_cross_backend(backend,tmp_path):
    import json
    from fastapi import HTTPException
    from app.api.customers import CustomerCreate,CustomerUpdate
    from app.services import auth,customers,data_lifecycle as privacy,platform_admin
    owner=auth.create_organization("Directory company")
    admin=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    payload={"code":"B1","name":"Bakery","address":"Test street 1","lat":48.1,"lon":11.5,"service_seconds":120}
    body=CustomerCreate.model_validate(payload)
    def create(_):
        try:
            return customers.create(admin,body)
        except HTTPException as exc:
            assert exc.status_code==409
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(create,range(2)))
    assert sum(x is None for x in results)==1
    item=next(x for x in results if x is not None)
    updated=customers.update(admin,item["id"],CustomerUpdate.model_validate({**payload,"revision":1,"name":"New name"}))
    assert updated["revision"]==2
    path=tmp_path/"customer-export.json"
    privacy.export_company(owner,path)
    assert json.loads(path.read_text())["customers"]==[updated]
    assert privacy.inspect(owner)["row_counts"]["customers"]==1
    platform_admin.set_active(owner,False,operator_label="test")
    receipt=privacy.erase_company(owner,confirm=owner,offline=True)
    assert receipt["deleted_rows"]["customers"]==1
    assert privacy.verify_erased(owner)["absent"]


def test_delivery_orders_cross_backend(backend,tmp_path):
    import json
    from datetime import date
    from fastapi import HTTPException
    from app.api.customers import CustomerCreate
    from app.api.delivery_orders import DeliveryOrderCreate
    from app.services import auth,customers,delivery_orders,data_lifecycle as privacy,platform_admin
    owner=auth.create_organization("Bookings")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    customer=customers.create(actor,CustomerCreate(code="A",name="Bakery",address="Test 1",lat=48,lon=11))
    body=DeliveryOrderCreate(customer_id=customer["id"],reference="REF-1",delivery_date=date(2026,12,1),demand=2)
    def create(_):
        try:
            return delivery_orders.create(actor,body)
        except HTTPException as exc:
            assert exc.status_code==409
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(create,range(2)))
    assert sum(item is None for item in results)==1
    order=next(item for item in results if item is not None)
    customers.delete(actor,customer["id"],1)
    assert delivery_orders.list_orders(actor,date(2026,12,1))==[order]
    path=tmp_path/"bookings-export.json"
    privacy.export_company(owner,path)
    assert json.loads(path.read_text())["delivery_orders"]==[order]
    assert privacy.inspect(owner)["row_counts"]["delivery_orders"]==1
    platform_admin.set_active(owner,False,operator_label="test")
    assert privacy.erase_company(owner,confirm=owner,offline=True)["deleted_rows"]["delivery_orders"]==1


def test_delivery_attestation_cross_backend(backend,tmp_path):
    import json
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent
    from app.services import auth,dispatch,drivers,execution,data_lifecycle as privacy
    from test_dispatch import seed
    owner=auth.create_organization("Handoff company")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(actor,"Driver")
    access=auth.digest(drivers.issue_credential(actor,driver["id"],7)["token"])
    release_command,_,_=seed(owner)
    release=dispatch.release(actor,DispatchRelease.model_validate(release_command))
    assignment=drivers.assign(actor,release["id"],"V1",driver["id"],1)
    body=DeliveryEvent(stop_sequence=1,expected_version=0,status="delivered",
                       request_key="handoff-event-key-001",handoff_method="reception_desk")
    with ThreadPoolExecutor(max_workers=2) as pool:
        one,two=pool.map(lambda _:execution.report(access,assignment["id"],body),range(2))
    assert one==two and one["handoff_method"]=="reception_desk"
    path=tmp_path/"handoff-export.json"
    privacy.export_company(owner,path)
    assert json.loads(path.read_text())["delivery_attestations"]==[{"event_id":one["id"],"method":"reception_desk"}]
    assert privacy.inspect(owner)["row_counts"]["delivery_attestations"]==1
    dispatch.cancel(actor,release["id"],1)
    with storage.connect() as db:
        db.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",release["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    assert privacy.inspect(owner)["row_counts"]["delivery_attestations"]==0


def test_notification_draft_cross_backend(backend,tmp_path):
    import json
    from fastapi import HTTPException
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent,NotificationApproval
    from app.services import auth,dispatch,drivers,execution,notification_drafts,data_lifecycle as privacy
    from test_dispatch import seed
    owner=auth.create_organization("Notification company")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    driver=drivers.create_driver(actor,"Driver")
    access=auth.digest(drivers.issue_credential(actor,driver["id"],7)["token"])
    release_command,_,_=seed(owner)
    release=dispatch.release(actor,DispatchRelease.model_validate(release_command))
    assignment=drivers.assign(actor,release["id"],"V1",driver["id"],1)
    event=execution.report(access,assignment["id"],DeliveryEvent(
        stop_sequence=1,expected_version=0,status="delivered",request_key="notify-event-key-001"))
    def approve(language):
        body=NotificationApproval(language=language,template_version=1,
            message=notification_drafts.TEMPLATES[language]["delivered"])
        try:
            return notification_drafts.approve(actor,release["id"],event["id"],body)
        except HTTPException as exc:
            assert exc.status_code==409
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(approve,["en","de"]))
    assert sum(x is None for x in results)==1
    winner=next(x for x in results if x is not None)
    assert approve(winner["language"])==winner
    path=tmp_path/"notification-export.json"
    privacy.export_company(owner,path)
    assert json.loads(path.read_text())["delivery_notification_drafts"]==[winner]
    assert privacy.inspect(owner)["row_counts"]["delivery_notification_drafts"]==1
    dispatch.cancel(actor,release["id"],1)
    with storage.connect() as db:
        db.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",release["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    assert privacy.inspect(owner)["row_counts"]["delivery_notification_drafts"]==0


def test_booking_allocation_cross_backend(backend,tmp_path):
    import json
    from datetime import date
    from fastapi import HTTPException
    from app.api.customers import CustomerCreate
    from app.api.delivery_orders import DeliveryOrderCreate
    from app.api.dispatch import DispatchRelease
    from app.services import auth,customers,delivery_orders,dispatch,data_lifecycle as privacy,platform_admin
    from test_dispatch import seed
    owner=auth.create_organization("Allocation company")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    c=customers.create(actor,CustomerCreate(code="A",name="Bakery",address="Test",lat=48.14,lon=11.59,service_seconds=60))
    item=delivery_orders.create(actor,DeliveryOrderCreate(customer_id=c["id"],reference="A",
                                delivery_date=date(2026,12,1),demand=3))
    command,_,_=seed(owner)
    def release(key):
        try:
            return dispatch.release(actor,DispatchRelease.model_validate({
                **command,"request_key":key,"booking_allocations":[{"order_id":item["id"],"booking_revision":1}]}))
        except HTTPException as exc:
            assert exc.status_code==409
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(release,["allocation-key-001","allocation-key-002"]))
    assert sum(x is None for x in results)==1
    winner=next(x for x in results if x is not None)
    dispatch.cancel(actor,winner["id"],1)
    with storage.connect() as db:
        db.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",winner["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    assert delivery_orders.list_orders(actor,date(2026,12,1))[0]["allocation"]["dispatch_status"] is None
    assert release("allocation-key-003") is None
    path=tmp_path/"allocation-export.json"
    privacy.export_company(owner,path)
    assert json.loads(path.read_text())["delivery_order_allocations"][0]["dispatch_id"]==winner["id"]
    platform_admin.set_active(owner,False,operator_label="test")
    assert privacy.erase_company(owner,confirm=owner,offline=True)["deleted_rows"]["delivery_order_allocations"]==1


def test_booking_outcome_and_retry_cross_backend(backend,tmp_path):
    import json
    from datetime import date
    from fastapi import HTTPException
    from app.api.customers import CustomerCreate
    from app.api.delivery_orders import DeliveryOrderCreate,BookingFollowup
    from app.api.dispatch import DispatchRelease
    from app.api.drivers import DeliveryEvent
    from app.services import auth,customers,delivery_orders,dispatch,drivers,execution,data_lifecycle as privacy,platform_admin
    from test_dispatch import seed
    owner=auth.create_organization("Reconciliation company")
    actor=auth.Principal(owner,auth.create_account(owner,"Admin","admin"),"admin")
    c=customers.create(actor,CustomerCreate(code="A",name="Bakery",address="Test",lat=48.14,lon=11.59,service_seconds=60))
    item=delivery_orders.create(actor,DeliveryOrderCreate(customer_id=c["id"],reference="A",
                                delivery_date=date(2026,12,1),demand=3))
    command,_,_=seed(owner)
    release=dispatch.release(actor,DispatchRelease.model_validate({
        **command,"booking_allocations":[{"order_id":item["id"],"booking_revision":1}]}))
    driver=drivers.create_driver(actor,"Driver")
    access=auth.digest(drivers.issue_credential(actor,driver["id"],7)["token"])
    assignment=drivers.assign(actor,release["id"],"V1",driver["id"],1)
    event=execution.report(access,assignment["id"],DeliveryEvent(
        stop_sequence=1,expected_version=0,status="failed",reason="customer_closed",request_key="reconcile-event-key-001"))
    def retry(reference):
        try:
            return delivery_orders.followup(actor,item["id"],BookingFollowup(
                action="retry_created",confirm_reviewed=True,confirm_not_delivered=True,
                reference=reference,delivery_date=date(2026,12,2)))
        except HTTPException as exc:
            assert exc.status_code==409
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(retry,["A-R1","A-R2"]))
    assert sum(x is None for x in results)==1
    winner=next(x for x in results if x is not None)
    assert retry(winner["retry_reference"])==winner
    dispatch.cancel(actor,release["id"],1)
    with storage.connect() as db:
        db.execute("UPDATE dispatches SET cancelled_at=? WHERE id=?",("2020-01-01T00:00:00+00:00",release["id"]))
    privacy.retention(owner,"2020-01-02",apply=True,confirm=owner,offline=True,operator_label="test")
    original=delivery_orders.list_orders(actor,date(2026,12,1))[0]
    assert original["outcome"]["event_id"]==event["id"]
    assert original["followup"]==winner
    path=tmp_path/"reconciliation-export.json"
    privacy.export_company(owner,path)
    exported=json.loads(path.read_text())
    assert exported["delivery_order_outcomes"][0]["outcome"]=="failed"
    assert exported["delivery_order_followups"]==[winner]
    platform_admin.set_active(owner,False,operator_label="test")
    removed=privacy.erase_company(owner,confirm=owner,offline=True)["deleted_rows"]
    assert removed["delivery_order_outcomes"]==removed["delivery_order_followups"]==1
