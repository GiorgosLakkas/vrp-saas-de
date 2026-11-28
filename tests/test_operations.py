"""Operations readiness, safe telemetry and backup/restore regression contracts."""
import logging
import os

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.services import operations, backup, auth


@pytest.fixture
def local(monkeypatch,tmp_path):
    monkeypatch.delenv("ROUTEPILOT_DATABASE_URL",raising=False)
    monkeypatch.delenv("OSRM_BASE_URL",raising=False)
    monkeypatch.setenv("DATABASE_PATH",str(tmp_path/"source.db"))
    return tmp_path


def test_readonly_schema_probe(local):
    assert not operations.database_ready()
    db.initialize_database()
    assert operations.database_ready()
    assert operations.database_ready()


def test_readiness_and_metrics(local,monkeypatch,caplog):
    assert not operations.database_ready()
    assert not (local/"source.db").exists()
    monkeypatch.setenv("ROUTEPILOT_OPERATIONS_LOG","1")
    with caplog.at_level(logging.INFO,logger="uvicorn.error"):
        with TestClient(app) as client:
            assert client.get("/live").json()=={"status":"alive"}
            ready=client.get("/ready")
            assert ready.status_code==200,ready.text
            assert ready.json()["checks"]=={"solver":True,"database":True,"job_supervisor":True,"routing":True}
            assert client.get("/ops/metrics").status_code==404
            assert client.get("/api/v1/runs/123456789?secret=hidden-customer").status_code==404
            monkeypatch.setattr(operations,"database_ready",lambda:False)
            response=client.get("/ready")
            assert response.status_code==503
            assert response.json()["checks"]["database"] is False
            snapshot=app.state.metrics.snapshot()
            assert any(r["group"]=="runs" and r["status_class"]=="4xx" for r in snapshot["http"])
            assert "123456789" not in str(snapshot)
    assert "hidden-customer" not in caplog.text and "123456789" not in caplog.text


def test_sqlite_backup_and_restore_preserve_tenant_data(local,monkeypatch):
    org=auth.create_organization("Company")
    account=auth.create_account(org,"Dispatcher","dispatcher")
    _,token=auth.issue_key(account)
    item=db.add_profile("Private",{},[],{},organization_id=org)
    from test_execution import seed_recovery_dispatch, advance_recovery_source, verify_recovery_dispatch
    fixture=seed_recovery_dispatch(org)
    archive=local/"backup.sqlite"
    backup.backup(archive)
    advance_recovery_source(fixture)
    assert archive.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        backup.backup(archive)
    target=local/"restore.db"
    backup.copy_sqlite(archive,target)
    with pytest.raises(FileExistsError):
        backup.copy_sqlite(archive,target)
    monkeypatch.setenv("DATABASE_PATH",str(target))
    assert db.list_profiles(org)==[item]
    assert db.list_profiles()==[]
    assert auth.authenticate(token).organization_id==org
    verify_recovery_dispatch(fixture)
    assert auth.authenticate(token) is None


def test_corrupt_and_missing_sqlite_rejected(local):
    broken=local/"broken.db"
    broken.write_bytes(b"not a database")
    with pytest.raises(Exception):
        backup.copy_sqlite(broken,local/"restored.db")
    assert not (local/"restored.db").exists()
    with pytest.raises(Exception):
        backup.backup(local/"missing.sqlite")
    assert not (local/"missing.sqlite").exists()
    assert not (local/"source.db").exists()
