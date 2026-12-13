"""Create least-privilege runtime grants in an isolated native demo database."""

import os
import secrets
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo

from .bootstrap import initialize

READ_ONLY = (
    "evidenced_source_assessment",
    "additional_control_results",
    "ops_complaint_totals",
    "bill_snapshot_cases",
    "bill_snapshot_sources",
    "incidents",
    "staff",
    "transactions",
    "tariffs",
    "deployments",
    "subscribers",
    "ocs_postings",
    "recharges",
    "alarms",
    "bill_cases",
    "mediation_events",
    "source_assessment",
    "copilot_chunks",
    "copilot_complaint_intents",
    "finance_scope_transactions",
    "correlated_alarms",
    "case_access",
)
READ_INSERT = (
    "usage_detection_events",
    "adjustments",
    "action_receipts",
    "audit_events",
    "simulator_postings",
    "adjustment_items",
    "decisions",
    "staged_source_records",
    "source_quarantine",
    "assessment_runs",
    "simulator_releases",
    "recovery_checks",
    "alert_outbox",
    "finance_recovery_evidence",
    "finance_replay_postings",
    "finance_loss_decisions",
    "source_batch_records",
    "operation_links",
    "alert_delivery",
)
READ_INSERT_UPDATE = (
    "copilot_business_attempts",
    "usage_stream_jobs",
    "incident_work",
    "source_batches",
    "copilot_live_attempts",
    "service_alerts",
    "simulator_balances",
    "subscriber_wallets",
    "dependency_health",
)


def create_private(path, content):
    if path.is_symlink() or path.exists() and path.stat().st_mode & 0o077:
        raise ValueError("private_file_permissions")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)


def grant_runtime(conn):
    conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    conn.execute("GRANT USAGE ON SCHEMA public TO telecom_app")
    conn.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO telecom_app")
    for privileges, tables in (
        ("SELECT", READ_ONLY),
        ("SELECT, INSERT", READ_INSERT),
        ("SELECT, INSERT, UPDATE", READ_INSERT_UPDATE),
        ("SELECT, INSERT, DELETE", ("sessions",)),
    ):
        # All strings are constants owned by this module.
        conn.execute(f"GRANT {privileges} ON TABLE {', '.join(tables)} TO telecom_app")
    conn.execute("REVOKE UPDATE ON adjustments FROM telecom_app")
    conn.execute("GRANT UPDATE (status,version) ON adjustments TO telecom_app")
    conn.execute("GRANT UPDATE (version,status,cause) ON incidents TO telecom_app")
    # PostgreSQL requires UPDATE for SELECT FOR SHARE. No role attribute is granted.
    conn.execute("GRANT UPDATE (username) ON staff TO telecom_app")
    conn.execute("GRANT UPDATE (lock_marker) ON case_access TO telecom_app")
    conn.execute("GRANT UPDATE (digest) ON sessions TO telecom_app")


def provision(socket, runtime_dir):
    if not Path(socket).is_dir() or Path(socket).stat().st_mode & 0o077:
        raise ValueError("private_socket_permissions")
    options = {"host": socket, "port": 55439}
    with psycopg.connect(**options, user="p9admin", dbname="postgres", autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname='telecom_p9'").fetchone():
            conn.execute("CREATE DATABASE telecom_p9")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname='telecom_app'").fetchone():
            conn.execute("CREATE ROLE telecom_app LOGIN")
    admin = make_conninfo(**options, user="p9admin", dbname="telecom_p9")
    stats = initialize(admin, Path(os.environ.get("P9_ACCOUNTS_FILE", "private/accounts.json")))
    with psycopg.connect(admin) as conn:
        grant_runtime(conn)
    create_private(
        runtime_dir / "runtime.dsn",
        make_conninfo(**options, user="telecom_app", dbname="telecom_p9").encode(),
    )
    create_private(runtime_dir / "token.key", secrets.token_bytes(32))
    create_private(runtime_dir / "admin.dsn", admin.encode())
    return stats


if __name__ == "__main__":
    sock = os.environ["P9_DB_SOCKET"]
    print(provision(sock, Path(os.environ["P9_RUNTIME_DIR"])))
