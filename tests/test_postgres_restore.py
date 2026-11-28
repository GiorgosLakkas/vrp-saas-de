"""Restore drill on two disposable databases; never target customer infrastructure."""
import os
from urllib.parse import urlsplit,urlunsplit
from uuid import uuid4

import pytest

from app import db
from app.services import auth, backup, storage


def test_native_postgres_backup_and_restore(monkeypatch,tmp_path):
    url=os.environ.get("ROUTEPILOT_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL service")
    import psycopg
    from psycopg import sql
    prefix="rp_restore_"+uuid4().hex
    names=[prefix+"_source",prefix+"_target"]
    def at(name):
        return urlunsplit(urlsplit(url)._replace(path="/"+name))
    with psycopg.connect(url,autocommit=True) as admin:
        created=[]
        try:
            for name in names:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                created.append(name)
            monkeypatch.setenv("ROUTEPILOT_DATABASE_URL",at(names[0]))
            org=auth.create_organization("Synthetic company")
            account=auth.create_account(org,"Dispatcher","dispatcher")
            _,token=auth.issue_key(account)
            profile=db.add_profile("Synthetic profile",{},[],{},organization_id=org)
            from test_execution import seed_recovery_dispatch, advance_recovery_source, verify_recovery_dispatch
            fixture=seed_recovery_dispatch(org)
            archive=tmp_path/"backup.dump"
            backup.backup(archive)
            advance_recovery_source(fixture)
            assert archive.stat().st_mode & 0o777 == 0o600
            with pytest.raises(RuntimeError):
                backup.restore_postgres(archive,at(names[0]))
            backup.restore_postgres(archive,at(names[1]))
            with pytest.raises(RuntimeError):
                backup.restore_postgres(archive,at(names[1]))
            monkeypatch.setenv("ROUTEPILOT_DATABASE_URL",at(names[1]))
            assert db.list_profiles(org)==[profile]
            assert db.list_profiles()==[]
            assert auth.authenticate(token).organization_id==org
            verify_recovery_dispatch(fixture)
            assert auth.authenticate(token) is None
            with storage.connect() as conn:
                assert conn.execute("SELECT MAX(version) AS v FROM routepilot_schema_migrations").fetchone()["v"]==storage.SCHEMA_VERSION
        finally:
            for name in reversed(created):
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
