"""Operator-only backup and fresh-target restore. Never expose via HTTP.

Archives include customer data and credential digests. Use encrypted storage
and restricted permissions. PostgreSQL requires compatible native client tools.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from app.services import storage


def _read_sqlite(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)


def _check_sqlite(conn):
    if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise RuntimeError("SQLite integrity check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("SQLite foreign key check failed")
    versions = [row[0] for row in conn.execute("SELECT version FROM routepilot_schema_migrations ORDER BY version")]
    if not versions or versions != list(range(1,len(versions)+1)) or versions[-1]>storage.SCHEMA_VERSION:
        raise RuntimeError("Unsupported backup schema")


@contextlib.contextmanager
def _private_output(destination):
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Destination already exists")
    fd, temp = tempfile.mkstemp(prefix=".routepilot-",dir=destination.parent)
    os.close(fd)
    temp = Path(temp)
    try:
        yield temp
        os.chmod(temp,0o600)
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        # Publish atomically without ever overwriting an existing destination.
        os.link(temp,destination)
    finally:
        temp.unlink(missing_ok=True)


def copy_sqlite(source,destination):
    with _private_output(destination) as temp:
        with contextlib.closing(_read_sqlite(source)) as src:
            with contextlib.closing(sqlite3.connect(temp)) as target:
                src.backup(target)
                _check_sqlite(target)


def _native(program,args,url):
    from psycopg.conninfo import conninfo_to_dict
    settings = conninfo_to_dict(url)
    names = {"dbname":"PGDATABASE","user":"PGUSER","password":"PGPASSWORD",
             "host":"PGHOST","hostaddr":"PGHOSTADDR","port":"PGPORT",
             "sslmode":"PGSSLMODE","sslrootcert":"PGSSLROOTCERT","sslcert":"PGSSLCERT",
             "sslkey":"PGSSLKEY","sslpassword":"PGSSLPASSWORD","channel_binding":"PGCHANNELBINDING",
             "options":"PGOPTIONS","connect_timeout":"PGCONNECT_TIMEOUT",
             "application_name":"PGAPPNAME","passfile":"PGPASSFILE",
             "target_session_attrs":"PGTARGETSESSIONATTRS"}
    if set(settings) - set(names):
        raise RuntimeError("Unsupported native client connection option")
    # Keep URL credentials out of argv, and prevent inherited libpq settings
    # from unexpectedly selecting another server. Explicit passfile supported.
    env = {k:v for k,v in os.environ.items() if not k.startswith("PG")}
    env.update({names[k]:v for k,v in settings.items()})
    env["PGCONNECT_TIMEOUT"] = "5"
    env.setdefault("PGPORT","5432")
    try:
        subprocess.run([program,*args],env=env,stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                       check=True,timeout=600)
    except (OSError,subprocess.SubprocessError):
        raise RuntimeError(program+" failed; verify client version, credentials and connectivity") from None


def backup(destination):
    url = storage.database_url()
    if not url:
        copy_sqlite(storage.database_path(),destination)
        return
    from psycopg.conninfo import conninfo_to_dict
    settings = conninfo_to_dict(url)
    if not all(settings.get(k) for k in ("dbname","host","user")):
        raise ValueError("Backup requires explicit database, host and user")
    with _private_output(destination) as temp:
        _native("pg_dump",["--format=custom","--no-owner","--no-acl","--no-password","--file",str(temp)],url)
        _native("pg_restore",["--list",str(temp)],url)


def restore_postgres(source,target_url):
    """Require a dedicated empty target; never restore into a live database."""
    import psycopg
    from urllib.parse import urlsplit
    if urlsplit(target_url).scheme not in ("postgres","postgresql"):
        raise ValueError("Target must be a PostgreSQL URL")
    # Explicit database/host/user prevents ambiguous libpq defaults.
    from psycopg.conninfo import conninfo_to_dict
    settings = conninfo_to_dict(target_url)
    if not all(settings.get(k) for k in ("dbname","host","user")):
        raise ValueError("Restore requires explicit database, host and user")
    with psycopg.connect(target_url,connect_timeout=5,port=settings.get("port","5432")) as conn:
        target_name = conn.execute("SELECT current_database()").fetchone()[0]
        if target_name in ("postgres","template0","template1") or not re.fullmatch(r"[A-Za-z0-9_]+",target_name):
            raise RuntimeError("Target must be a dedicated database")
        source_url = storage.database_url()
        if source_url:
            with psycopg.connect(source_url,connect_timeout=5) as original:
                source_name = original.execute("SELECT current_database()").fetchone()[0]
            if target_name == source_name:
                raise RuntimeError("Target database name must differ from configured source")
        occupied = conn.execute("""
            SELECT EXISTS (SELECT 1 FROM pg_namespace
                WHERE nspname NOT IN ('public','information_schema')
                AND nspname NOT LIKE 'pg_%')
            OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
                WHERE n.nspname='public')
            OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON p.pronamespace=n.oid
                WHERE n.nspname='public')
            OR EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON t.typnamespace=n.oid
                WHERE n.nspname='public')
        """).fetchone()[0]
        if occupied:
            raise RuntimeError("Target database is not empty")
    _native("pg_restore",["--dbname="+target_name,"--no-password","--no-owner","--no-acl",
                          "--single-transaction","--exit-on-error",str(Path(source).absolute())],target_url)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    save=sub.add_parser("backup")
    save.add_argument("destination")
    restore=sub.add_parser("restore-sqlite")
    restore.add_argument("source")
    restore.add_argument("destination")
    pg=sub.add_parser("restore-postgres")
    pg.add_argument("source")
    pg.add_argument("--confirm-empty-target",action="store_true",required=True)
    args=parser.parse_args()
    try:
        if args.command=="backup":
            backup(args.destination)
        elif args.command=="restore-sqlite":
            copy_sqlite(args.source,args.destination)
        else:
            restore_postgres(args.source,os.environ["ROUTEPILOT_RESTORE_DATABASE_URL"])
    except Exception:
        parser.exit(1,"Backup/restore failed. Check permissions, schema, tool compatibility and empty target. No credentials printed.\n")
    print("Backup/restore completed. Protect the archive and validate restored data before use.")


if __name__=="__main__":
    main()
