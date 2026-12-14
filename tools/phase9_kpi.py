"""Read a single synthetic workflow snapshot. Supply release time only for a recorded drill."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from psycopg import connect
from psycopg.rows import dict_row

from app import monitor, revenue
from app.security import verify_audit
from tools.phase9_ledger import local_dsn


def rollback_observation(incident, stamps, release):
    """Use an observed drill origin, never the date in a synthetic tariff."""
    verified = (
        stamps.get("incident.recover")
        if incident["recovery_verified"] and incident["rollback_done"]
        else None
    )
    elapsed = None
    if release is not None:
        if release.tzinfo is None:
            raise ValueError("release_time_requires_utc_offset")
        release = release.astimezone(timezone.utc)
        if verified is None or any(
            at < release
            for key, at in stamps.items()
            if key in {"alarm.correlate", "incident.confirm", "incident.recover"}
        ):
            raise ValueError("require_ordered_release_and_verified_rollback")
        elapsed = (verified - release).total_seconds()
    return {
        "incident": "INC-42",
        "operator_release_at": release.isoformat() if release else None,
        "verified_at": verified.isoformat() if verified else None,
        "release_to_verification_seconds": elapsed,
    }


def report(conn, release):
    records = conn.execute("SELECT * FROM audit_events ORDER BY seq")
    if not verify_audit(records):
        raise ValueError("invalid_audit_chain")
    incidents = {row["id"]: revenue.summary(conn, row) for row in conn.execute("SELECT * FROM incidents")}
    timelines = monitor.workflow_times(conn)
    return {
        "scope": "Local synthetic measurements. Intervals without both endpoints are unobserved.",
        "metrics": {
            **monitor.processing_metrics(conn),
            **monitor.workflow_metrics(incidents.values(), timelines),
        },
        "rollback": rollback_observation(incidents["INC-42"], timelines.get("INC-42", {}), release),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--release-at",
        type=datetime.fromisoformat,
        help="Operator-observed INC-42 drill start in ISO 8601 with UTC offset",
    )
    args = parser.parse_args()
    with connect(local_dsn(args.dsn_file), row_factory=dict_row, options="-c timezone=UTC") as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = report(conn, args.release_at)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2, sort_keys=True)
        output.write("\n")


if __name__ == "__main__":
    main()
