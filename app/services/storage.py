"""Database connections and ordered schema migrations, independent of HTTP/solver.

SQLite remains the default. PostgreSQL is selected only by an explicit
ROUTEPILOT_DATABASE_URL. Never silently fall back when PostgreSQL fails.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_DATABASE_PATH = Path(__file__).resolve().parents[2] / "data" / "routepilot.db"
SCHEMA_VERSION = 20
MIGRATION_LOCK = 11601101
RUN_HISTORY_LOCK = 11601102


def database_path() -> Path:
    return Path(os.environ.get("DATABASE_PATH") or DEFAULT_DATABASE_PATH).expanduser()


def database_url() -> str:
    url = os.environ.get("ROUTEPILOT_DATABASE_URL", "").strip()
    if url and urlsplit(url).scheme not in ("postgresql", "postgres"):
        raise ValueError("ROUTEPILOT_DATABASE_URL must be a PostgreSQL URL")
    return url


class Connection:
    def __init__(self, raw, postgres: bool):
        self.raw = raw
        self.postgres = postgres

    def execute(self, sql, params=()):
        # Only constant, internal repository SQL uses qmark placeholders.
        if self.postgres:
            sql = sql.replace("?", "%s")
        return self.raw.execute(sql, params)

    def insert_id(self, sql, params):
        if self.postgres:
            return int(self.execute(sql + " RETURNING id", params).fetchone()["id"])
        return int(self.execute(sql, params).lastrowid)

    def serialize_run_history(self):
        if self.postgres:
            self.execute("SELECT pg_advisory_xact_lock(?)", (RUN_HISTORY_LOCK,))


def _migrate(db):
    # Migration DDL and version recording are a single transaction. Lock
    # concurrent initializers across local SQLite or PostgreSQL connections.
    if db.postgres:
        db.execute("SELECT pg_advisory_xact_lock(?)", (MIGRATION_LOCK,))
    else:
        db.execute("BEGIN IMMEDIATE")
    db.execute("""
        CREATE TABLE IF NOT EXISTS routepilot_schema_migrations (
            version INTEGER PRIMARY KEY
        )
    """)
    versions = [row["version"] for row in db.execute(
        "SELECT version FROM routepilot_schema_migrations ORDER BY version"
    ).fetchall()]
    if len(versions) > SCHEMA_VERSION or versions != list(range(1, len(versions) + 1)):
        raise RuntimeError("Unsupported RoutePilot database schema version")
    if not versions:
        # Existing pre-versioned SQLite files already contain these tables.
        # CREATE IF NOT EXISTS adopts them without rewriting IDs or snapshots.
        pk = "BIGSERIAL PRIMARY KEY" if db.postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        numeric = "DOUBLE PRECISION" if db.postgres else "REAL"
        db.execute(f"""
            CREATE TABLE IF NOT EXISTS fleet_profiles (
                id {pk},
                name TEXT NOT NULL,
                depot_json TEXT NOT NULL,
                vehicles_json TEXT NOT NULL,
                solver_config_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        db.execute(f"""
            CREATE TABLE IF NOT EXISTS optimization_runs (
                id {pk},
                created_at TEXT NOT NULL,
                scenario_name TEXT NOT NULL,
                order_count INTEGER NOT NULL,
                initial_distance_km {numeric} NOT NULL,
                optimized_distance_km {numeric} NOT NULL,
                savings_percent {numeric} NOT NULL,
                feasible INTEGER NOT NULL,
                request_json TEXT NOT NULL,
                response_json TEXT NOT NULL
            )
        """)
        # Fail rather than stamping an incompatible pre-existing schema.
        db.execute("SELECT id,name,depot_json,vehicles_json,solver_config_json,created_at FROM fleet_profiles WHERE 1=0")
        db.execute("SELECT id,created_at,scenario_name,order_count,initial_distance_km,optimized_distance_km,savings_percent,feasible,request_json,response_json FROM optimization_runs WHERE 1=0")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (1,))
    if 2 not in versions:
        db.execute("""
            CREATE TABLE organizations (
                id TEXT PRIMARY KEY, name TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE accounts (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin','dispatcher','viewer'))
            )
        """)
        db.execute("""
            CREATE TABLE access_keys (
                id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
                token_digest TEXT UNIQUE NOT NULL, expires_at BIGINT NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0,1))
            )
        """)
        db.execute("ALTER TABLE fleet_profiles ADD COLUMN organization_id TEXT REFERENCES organizations(id)")
        db.execute("ALTER TABLE optimization_runs ADD COLUMN organization_id TEXT REFERENCES organizations(id)")
        db.execute("CREATE INDEX profiles_organization_idx ON fleet_profiles(organization_id,id)")
        db.execute("CREATE INDEX runs_organization_idx ON optimization_runs(organization_id,id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (2,))
    if 3 not in versions:
        db.execute("""
            CREATE TABLE browser_sessions (
                token_digest TEXT PRIMARY KEY,
                key_id TEXT NOT NULL REFERENCES access_keys(id),
                expires_at BIGINT NOT NULL
            )
        """)
        db.execute("CREATE INDEX browser_sessions_expiry_idx ON browser_sessions(expires_at)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (3,))
    if 4 not in versions:
        db.execute("ALTER TABLE accounts ADD COLUMN active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1))")
        db.execute("""
            CREATE TABLE company_audit (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                actor_id TEXT NOT NULL REFERENCES accounts(id),
                target_id TEXT NOT NULL REFERENCES accounts(id),
                action TEXT NOT NULL,
                created_at BIGINT NOT NULL
            )
        """)
        db.execute("CREATE INDEX company_audit_org_idx ON company_audit(organization_id,created_at,id)")
        db.execute("CREATE INDEX accounts_org_idx ON accounts(organization_id,id)")
        db.execute("CREATE INDEX access_keys_account_idx ON access_keys(account_id,id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (4,))
    if 5 not in versions:
        db.execute("""
            CREATE TABLE planning_scenarios (
                id TEXT PRIMARY KEY,
                organization_id TEXT REFERENCES organizations(id),
                name TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision>=1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX scenarios_org_idx ON planning_scenarios(organization_id,updated_at,id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (5,))
    if 6 not in versions:
        db.execute("""
            CREATE TABLE job_supervisor (
                id INTEGER PRIMARY KEY CHECK (id=1), epoch TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE optimization_jobs (
                id TEXT PRIMARY KEY,
                organization_id TEXT REFERENCES organizations(id),
                status TEXT NOT NULL CHECK (status IN ('queued','running','cancelling','succeeded','failed','cancelled')),
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                payload_json TEXT,
                result_json TEXT,
                error_json TEXT
            )
        """)
        db.execute("CREATE INDEX jobs_queue_idx ON optimization_jobs(status,created_at,id)")
        db.execute("CREATE INDEX jobs_owner_idx ON optimization_jobs(organization_id,finished_at,id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (6,))
    if 7 not in versions:
        db.execute("""ALTER TABLE organizations ADD COLUMN plan TEXT NOT NULL DEFAULT 'pilot'
                      CHECK (plan IN ('pilot','starter','growth','scale'))""")
        db.execute("""
            CREATE TABLE monthly_compute_usage (
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                period TEXT NOT NULL,
                optimization_attempts INTEGER NOT NULL DEFAULT 0 CHECK (optimization_attempts>=0),
                evaluation_attempts INTEGER NOT NULL DEFAULT 0 CHECK (evaluation_attempts>=0),
                PRIMARY KEY(organization_id,period)
            )
        """)
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (7,))
    if 8 not in versions:
        db.execute("""ALTER TABLE organizations ADD COLUMN active INTEGER NOT NULL DEFAULT 1
                      CHECK (active IN (0,1))""")
        db.execute("""
            CREATE TABLE platform_audit (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                operator_label TEXT NOT NULL,
                action TEXT NOT NULL,
                target_id TEXT,
                detail TEXT NOT NULL,
                created_at BIGINT NOT NULL
            )
        """)
        db.execute("CREATE INDEX platform_audit_org_idx ON platform_audit(organization_id,created_at,id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (8,))
    if 9 not in versions:
        db.execute("""
            CREATE TABLE dispatches (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                source_run_id BIGINT NOT NULL,
                scenario_id TEXT NOT NULL,
                scenario_revision INTEGER NOT NULL CHECK (scenario_revision>=1),
                delivery_date TEXT NOT NULL,
                shift_start TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('released','cancelled')),
                revision INTEGER NOT NULL CHECK (revision>=1),
                approved_by TEXT NOT NULL REFERENCES accounts(id),
                created_at TEXT NOT NULL,
                break_reviewed INTEGER NOT NULL CHECK (break_reviewed IN (0,1)),
                request_key TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                cancelled_at TEXT,
                cancelled_by TEXT REFERENCES accounts(id),
                UNIQUE(organization_id,request_key)
            )
        """)
        db.execute("CREATE UNIQUE INDEX dispatch_active_date_idx ON dispatches(organization_id,delivery_date) WHERE status='released'")
        db.execute("CREATE INDEX dispatch_owner_idx ON dispatches(organization_id,delivery_date,id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (9,))
    if 10 not in versions:
        db.execute("""
            CREATE TABLE drivers (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                name TEXT NOT NULL,
                active INTEGER NOT NULL CHECK (active IN (0,1)),
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL REFERENCES accounts(id),
                credential_digest TEXT UNIQUE,
                credential_expires_at BIGINT,
                credential_issued_at TEXT,
                UNIQUE(organization_id,id)
            )
        """)
        db.execute("CREATE INDEX drivers_owner_idx ON drivers(organization_id,id)")
        db.execute("CREATE UNIQUE INDEX dispatch_owner_identity_idx ON dispatches(organization_id,id)")
        db.execute("""
            CREATE TABLE driver_assignments (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                dispatch_id TEXT NOT NULL,
                driver_id TEXT NOT NULL,
                vehicle_id TEXT NOT NULL,
                assigned_at TEXT NOT NULL,
                assigned_by TEXT NOT NULL REFERENCES accounts(id),
                revoked_at TEXT,
                revoked_by TEXT REFERENCES accounts(id),
                FOREIGN KEY(organization_id,dispatch_id) REFERENCES dispatches(organization_id,id) ON DELETE CASCADE,
                FOREIGN KEY(organization_id,driver_id) REFERENCES drivers(organization_id,id)
            )
        """)
        db.execute("CREATE INDEX assignments_owner_idx ON driver_assignments(organization_id,dispatch_id,id)")
        db.execute("CREATE INDEX assignments_driver_idx ON driver_assignments(organization_id,driver_id,id)")
        db.execute("CREATE UNIQUE INDEX assignments_active_vehicle_idx ON driver_assignments(dispatch_id,vehicle_id) WHERE revoked_at IS NULL")
        db.execute("CREATE UNIQUE INDEX assignments_active_driver_idx ON driver_assignments(dispatch_id,driver_id) WHERE revoked_at IS NULL")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (10,))
    if 11 not in versions:
        db.execute("""
            CREATE TABLE driver_sessions (
                token_digest TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                driver_id TEXT NOT NULL,
                credential_digest TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                FOREIGN KEY(organization_id,driver_id) REFERENCES drivers(organization_id,id) ON DELETE CASCADE
            )
        """)
        db.execute("CREATE INDEX driver_sessions_driver_idx ON driver_sessions(organization_id,driver_id)")
        db.execute("CREATE INDEX driver_sessions_expiry_idx ON driver_sessions(expires_at)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (11,))
    if 12 not in versions:
        db.execute("CREATE UNIQUE INDEX assignments_owner_release_identity_idx ON driver_assignments(organization_id,dispatch_id,id)")
        db.execute("""
            CREATE TABLE delivery_events (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                dispatch_id TEXT NOT NULL,
                assignment_id TEXT NOT NULL,
                vehicle_id TEXT NOT NULL,
                stop_sequence INTEGER NOT NULL CHECK (stop_sequence>=1),
                order_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version BETWEEN 1 AND 2),
                status TEXT NOT NULL CHECK (status IN ('arrived','delivered','failed','skipped')),
                reason TEXT CHECK (reason IN ('customer_closed','customer_unavailable','refused','incorrect_address','damaged_goods','access_problem','other')),
                recorded_at TEXT NOT NULL,
                request_key TEXT NOT NULL,
                CHECK ((status IN ('failed','skipped') AND reason IS NOT NULL) OR
                       (status IN ('arrived','delivered') AND reason IS NULL)),
                FOREIGN KEY(organization_id,dispatch_id,assignment_id)
                    REFERENCES driver_assignments(organization_id,dispatch_id,id) ON DELETE CASCADE,
                UNIQUE(organization_id,assignment_id,request_key),
                UNIQUE(organization_id,dispatch_id,vehicle_id,stop_sequence,version)
            )
        """)
        db.execute("CREATE INDEX delivery_events_owner_idx ON delivery_events(organization_id,dispatch_id,vehicle_id,stop_sequence,version)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (12,))
    if 13 not in versions:
        db.execute("CREATE UNIQUE INDEX delivery_events_owner_identity_idx ON delivery_events(organization_id,id)")
        db.execute("CREATE UNIQUE INDEX accounts_owner_identity_idx ON accounts(organization_id,id)")
        db.execute("""
            CREATE TABLE delivery_exception_decisions (
                event_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK (action IN ('retry_planned','customer_contact_required','closed_no_retry')),
                recorded_at TEXT NOT NULL,
                FOREIGN KEY(organization_id,event_id) REFERENCES delivery_events(organization_id,id) ON DELETE CASCADE,
                FOREIGN KEY(organization_id,actor_id) REFERENCES accounts(organization_id,id)
            )
        """)
        db.execute("CREATE INDEX exception_decisions_owner_idx ON delivery_exception_decisions(organization_id,event_id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (13,))
    if 14 not in versions:
        db.execute("""
            CREATE TABLE customers (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                address TEXT NOT NULL,
                lat DOUBLE PRECISION NOT NULL CHECK (lat BETWEEN -90 AND 90),
                lon DOUBLE PRECISION NOT NULL CHECK (lon BETWEEN -180 AND 180),
                service_seconds DOUBLE PRECISION NOT NULL CHECK (service_seconds BETWEEN 0 AND 86400),
                revision INTEGER NOT NULL CHECK (revision>=1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(organization_id,code)
            )
        """)
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (14,))
    if 15 not in versions:
        db.execute("""
            CREATE TABLE delivery_orders (
                id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL REFERENCES organizations(id),
                reference TEXT NOT NULL,
                customer_id TEXT NOT NULL,
                customer_code TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                customer_address TEXT NOT NULL,
                lat DOUBLE PRECISION NOT NULL CHECK(lat BETWEEN -90 AND 90),
                lon DOUBLE PRECISION NOT NULL CHECK(lon BETWEEN -180 AND 180),
                delivery_date TEXT NOT NULL,
                demand DOUBLE PRECISION NOT NULL CHECK(demand>=0),
                service_seconds DOUBLE PRECISION NOT NULL CHECK(service_seconds BETWEEN 0 AND 86400),
                earliest_seconds DOUBLE PRECISION CHECK(earliest_seconds BETWEEN 0 AND 86400),
                latest_seconds DOUBLE PRECISION CHECK(latest_seconds BETWEEN 0 AND 86400),
                priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 100),
                status TEXT NOT NULL CHECK(status IN ('open','cancelled')),
                revision INTEGER NOT NULL CHECK(revision>=1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK(earliest_seconds IS NULL OR latest_seconds IS NULL OR earliest_seconds<=latest_seconds),
                UNIQUE(organization_id,reference)
            )
        """)
        db.execute("CREATE INDEX delivery_orders_owner_date_idx ON delivery_orders(organization_id,delivery_date,reference)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (15,))
    if 16 not in versions:
        db.execute("""
            CREATE TABLE delivery_attestations (
                event_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                method TEXT NOT NULL CHECK(method IN ('recipient_handoff','reception_desk','authorized_dropoff')),
                FOREIGN KEY(organization_id,event_id)
                    REFERENCES delivery_events(organization_id,id) ON DELETE CASCADE
            )
        """)
        db.execute("CREATE INDEX delivery_attestations_owner_idx ON delivery_attestations(organization_id,event_id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (16,))
    if 17 not in versions:
        db.execute("""
            CREATE TABLE delivery_notification_drafts (
                event_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                language TEXT NOT NULL CHECK(language IN ('de','en')),
                template_version INTEGER NOT NULL CHECK(template_version>=1),
                message TEXT NOT NULL,
                approved_at TEXT NOT NULL,
                FOREIGN KEY(organization_id,event_id)
                    REFERENCES delivery_events(organization_id,id) ON DELETE CASCADE,
                FOREIGN KEY(organization_id,actor_id)
                    REFERENCES accounts(organization_id,id)
            )
        """)
        db.execute("CREATE INDEX notification_drafts_owner_idx ON delivery_notification_drafts(organization_id,event_id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (17,))
    if 18 not in versions:
        db.execute("CREATE UNIQUE INDEX delivery_orders_owner_identity_idx ON delivery_orders(organization_id,id)")
        db.execute("""
            CREATE TABLE delivery_order_allocations (
                order_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                dispatch_id TEXT NOT NULL,
                booking_revision INTEGER NOT NULL CHECK(booking_revision>=1),
                reference TEXT NOT NULL,
                vehicle_id TEXT NOT NULL,
                stop_sequence INTEGER NOT NULL CHECK(stop_sequence>=1),
                allocated_at TEXT NOT NULL,
                FOREIGN KEY(organization_id,order_id)
                    REFERENCES delivery_orders(organization_id,id),
                UNIQUE(organization_id,dispatch_id,vehicle_id,stop_sequence)
            )
        """)
        db.execute("CREATE INDEX order_allocations_owner_idx ON delivery_order_allocations(organization_id,dispatch_id)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (18,))
    if 19 not in versions:
        db.execute("CREATE UNIQUE INDEX allocations_owner_order_idx ON delivery_order_allocations(organization_id,order_id)")
        db.execute("""
            CREATE TABLE delivery_order_outcomes (
                order_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK(outcome IN ('delivered','failed','skipped','cancelled_unresolved')),
                event_id TEXT UNIQUE,
                reason TEXT,
                handoff_method TEXT,
                recorded_at TEXT NOT NULL,
                CHECK((outcome='cancelled_unresolved' AND event_id IS NULL) OR
                      (outcome<>'cancelled_unresolved' AND event_id IS NOT NULL)),
                FOREIGN KEY(organization_id,order_id)
                    REFERENCES delivery_order_allocations(organization_id,order_id)
            )
        """)
        db.execute("""
            CREATE TABLE delivery_order_followups (
                order_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('retry_created','closed_no_retry')),
                retry_order_id TEXT UNIQUE,
                retry_reference TEXT,
                retry_date TEXT,
                recorded_at TEXT NOT NULL,
                CHECK((action='retry_created' AND retry_order_id IS NOT NULL AND retry_reference IS NOT NULL AND retry_date IS NOT NULL) OR
                      (action='closed_no_retry' AND retry_order_id IS NULL AND retry_reference IS NULL AND retry_date IS NULL)),
                FOREIGN KEY(organization_id,order_id)
                    REFERENCES delivery_order_allocations(organization_id,order_id),
                FOREIGN KEY(organization_id,retry_order_id)
                    REFERENCES delivery_orders(organization_id,id),
                FOREIGN KEY(organization_id,actor_id)
                    REFERENCES accounts(organization_id,id)
            )
        """)
        db.execute("CREATE INDEX order_outcomes_owner_idx ON delivery_order_outcomes(organization_id,order_id)")
        db.execute("CREATE INDEX order_followups_owner_idx ON delivery_order_followups(organization_id,order_id)")
        # Recover only exact previously approved allocation links. Never infer
        # an outcome from a matching reference alone or an archived release.
        db.execute("""
            INSERT INTO delivery_order_outcomes
                (order_id,organization_id,outcome,event_id,reason,handoff_method,recorded_at)
            SELECT a.order_id,a.organization_id,e.status,e.id,e.reason,t.method,e.recorded_at
            FROM delivery_order_allocations a
            JOIN delivery_events e ON e.organization_id=a.organization_id AND e.dispatch_id=a.dispatch_id
                AND e.vehicle_id=a.vehicle_id AND e.stop_sequence=a.stop_sequence AND e.order_id=a.reference
            LEFT JOIN delivery_attestations t ON t.organization_id=e.organization_id AND t.event_id=e.id
            WHERE e.status IN ('delivered','failed','skipped')
        """)
        db.execute("""
            INSERT INTO delivery_order_outcomes
                (order_id,organization_id,outcome,recorded_at)
            SELECT a.order_id,a.organization_id,'cancelled_unresolved',d.cancelled_at
            FROM delivery_order_allocations a
            JOIN dispatches d ON d.organization_id=a.organization_id AND d.id=a.dispatch_id
            WHERE d.status='cancelled' AND d.cancelled_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM delivery_order_outcomes o WHERE o.order_id=a.order_id
                  AND o.organization_id=a.organization_id)
        """)
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (19,))
    if 20 not in versions:
        # Sprint 22A: tenant-scoped optimization-job idempotency keys. scope is
        # the organization ID, or '' for trusted unowned local mode, so the
        # UNIQUE constraint also applies where organization_id is NULL. job_id
        # deliberately has no foreign key: a key must outlive a pruned job so a
        # late retry can never create a second job. job_id is NULL only when
        # the attempt was charged but queue admission was rejected.
        db.execute("""
            CREATE TABLE optimization_job_requests (
                scope TEXT NOT NULL,
                request_key TEXT NOT NULL,
                organization_id TEXT REFERENCES organizations(id),
                request_hash TEXT NOT NULL,
                job_id TEXT,
                created_at TEXT NOT NULL,
                expires_at BIGINT NOT NULL,
                PRIMARY KEY(scope,request_key),
                CHECK((organization_id IS NULL AND scope='') OR scope=organization_id)
            )
        """)
        db.execute("CREATE INDEX job_requests_expiry_idx ON optimization_job_requests(expires_at)")
        db.execute("INSERT INTO routepilot_schema_migrations(version) VALUES (?)", (20,))
    db.raw.commit()


def _ensure_schema(db):
    """Read current schema without taking the migration writer lock.

    A missing or older schema still goes through the original serialized
    migration path, which re-reads versions under its lock. Never cache a
    successful check across connections or database replacements.
    """
    if db.postgres:
        exists = db.execute("SELECT to_regclass('routepilot_schema_migrations') IS NOT NULL AS present").fetchone()["present"]
    else:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routepilot_schema_migrations'").fetchone() is not None
    if exists:
        versions = [row["version"] for row in db.execute(
            "SELECT version FROM routepilot_schema_migrations ORDER BY version"
        ).fetchall()]
        if len(versions) > SCHEMA_VERSION or versions != list(range(1, len(versions) + 1)):
            raise RuntimeError("Unsupported RoutePilot database schema version")
        if len(versions) == SCHEMA_VERSION:
            # Release PostgreSQL's read transaction before the caller starts
            # its own transaction / advisory locks.
            db.raw.commit()
            return
    db.raw.rollback()
    _migrate(db)


@contextmanager
def connect():
    url = database_url()
    if url:
        import psycopg
        from psycopg.rows import dict_row
        raw = psycopg.connect(url, row_factory=dict_row, connect_timeout=5)
    else:
        path = database_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(str(path), timeout=10)
        raw.row_factory = sqlite3.Row
    db = Connection(raw, bool(url))
    try:
        if not url:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA foreign_keys=ON")
        _ensure_schema(db)
        yield db
        raw.commit()
    except BaseException:
        raw.rollback()
        raise
    finally:
        raw.close()
