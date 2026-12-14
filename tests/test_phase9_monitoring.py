"""S5 metrics and a local process stop/resume replay of durable usage intake."""

import json
import os
import selectors
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import connect, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import data, monitor
from app.bootstrap import initialize
from app.main import create_app
from app.privacy import PrivacyBoundary
from app.security import digest, verify_audit
from tools.phase9_kpi import report, rollback_observation
from tools.phase9_smoke import Trial, action, approve, execute_request, expect, propose

ROOT = Path(__file__).resolve().parents[1]
WORKER = "tools.phase9_stream_worker"


@pytest.fixture
def monitoring(tmp_path):
    base = os.environ.get("P9_TEST_DATABASE_URL")
    if not base:
        pytest.skip("P9_TEST_DATABASE_URL required")
    name = "s5_" + uuid4().hex
    schema = sql.Identifier(name)
    scoped = make_conninfo(base, options=f"-c search_path={name} -c timezone=UTC")
    with connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            initialize(scoped, tmp_path / "accounts.json")
            with connect(scoped, row_factory=dict_row, autocommit=True) as conn:
                yield conn, tmp_path, scoped
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def usage_file(conn, tmp_path, transaction_id):
    row = conn.execute("SELECT * FROM transactions WHERE id=%s", (transaction_id,)).fetchone()

    def utc(value):
        return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    line = ",".join(
        (
            row["id"],
            row["subscriber_token"],
            row["service"],
            utc(row["occurred_at"]),
            utc(row["arrival_at"]),
            str(row["quantity"]),
            row["unit"],
            row["circle"],
            row["plan"],
            str(row["actual_paise"]),
            "synthetic-flow",
        )
    )
    payload = (",".join(data.FIELDS) + "\n" + line + "\n").encode("ascii")
    filename = transaction_id.lower() + ".csv"
    (tmp_path / filename).write_bytes(payload)
    return filename, sha256(payload).hexdigest()


def register(conn, tmp_path, transaction_id):
    filename, checksum = usage_file(conn, tmp_path, transaction_id)
    arrival_correlation = uuid4().hex
    with conn.transaction():
        result = data.ingest_registered(conn, tmp_path, filename, "usage", checksum, expected_rows=1)
        monitor.enqueue_usage(conn, result["id"], arrival_correlation)
        monitor.audit(conn, "operator", "source.intake", result["id"], "ok", arrival_correlation)
    return result["id"], arrival_correlation


def worker_env(dsn):
    env = {**os.environ, "P9_DATABASE_URL": dsn, "P9_LIVE_SMOKE": "0"}
    for key in ("P9_DATABASE_URL_FILE", "OPENAI_API_KEY", "P9_CHROMA_URL"):
        env.pop(key, None)
    return env


def stop_in_flight(dsn):
    script = """
import os, sys
from psycopg import connect
from psycopg.rows import dict_row
from app.monitor import drain_one
with connect(os.environ['P9_DATABASE_URL'], row_factory=dict_row) as conn:
    assert drain_one(conn)['state'] == 'completed'
    print('checkpoint_uncommitted', flush=True)
    sys.stdin.readline()
"""
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", script],
        cwd=ROOT,
        env=worker_env(dsn),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        with selectors.DefaultSelector() as wait:
            wait.register(proc.stdout, selectors.EVENT_READ)
            assert wait.select(12), "worker did not reach an uncommitted checkpoint"
            assert proc.stdout.readline() == b"checkpoint_uncommitted\n"
    finally:
        proc.terminate()
        proc.communicate(timeout=5)
    assert proc.returncode != 0


def test_stream_process_stop_replay_and_trace(monitoring, record_property):
    conn, tmp_path, dsn = monitoring
    first_id, arrival = register(conn, tmp_path, "T011")
    second_id, _ = register(conn, tmp_path, "P8")
    assert register(conn, tmp_path, "T011")[0] == first_id
    with conn.transaction():
        conn.execute("UPDATE usage_stream_jobs SET enqueued_at=now()-interval '61 seconds'")
        monitor.observe_usage(conn, PrivacyBoundary(), uuid4().hex)
    assert monitor.blocked(conn, "usage_stream")
    stop_in_flight(dsn)
    assert monitor.usage_metrics(conn)["stream_pending"] == 2
    assert not conn.execute(
        "SELECT 1 FROM assessment_runs WHERE batch_id=ANY(%s)", ([first_id, second_id],)
    ).fetchall()
    start = monotonic()
    job = subprocess.run(
        [sys.executable, "-B", "-m", WORKER],
        cwd=ROOT,
        env=worker_env(dsn),
        capture_output=True,
        check=True,
        timeout=30,
    )
    elapsed_ms = round((monotonic() - start) * 1000, 2)
    record_property("catch_up_ms", elapsed_ms)
    assert json.loads(job.stdout) == {"completed": 2, "held": 0}
    retry = subprocess.run(
        [sys.executable, "-B", "-m", WORKER],
        cwd=ROOT,
        env=worker_env(dsn),
        capture_output=True,
        check=True,
        timeout=8,
    )
    assert json.loads(retry.stdout) == {"completed": 0, "held": 0}
    stats = monitor.usage_metrics(conn)
    assert (
        stats["stream_pending"] == 0
        and stats["stream_completed"] == 2
        and stats["stream_max_wait_seconds"] >= 61
    )
    assert conn.execute("SELECT count(*) AS n FROM assessment_runs").fetchone()["n"] == 2
    flows = conn.execute(
        """
        SELECT correlation,flow FROM operation_links WHERE flow=%s
    """,
        (digest("flow/" + first_id)[:24],),
    ).fetchall()
    correlations = {flow["correlation"] for flow in flows}
    assert arrival in correlations and len(correlations) == 2
    stages = conn.execute(
        """
        SELECT e.action FROM audit_events e JOIN operation_links l USING(correlation)
        WHERE l.flow=%s
    """,
        (digest("flow/INC-42")[:24],),
    ).fetchall()
    assert {"source.intake", "assessment.run", "alarm.correlate", "incident.associate"} <= {
        r["action"] for r in stages
    }
    recovered_at = datetime.now(timezone.utc)
    with conn.transaction():
        for seconds in (0, 30, 60):
            monitor.observe_usage(
                conn, PrivacyBoundary(), uuid4().hex, now=recovered_at + timedelta(seconds=seconds)
            )
    assert not monitor.blocked(conn, "usage_stream")
    assert (
        next(r for r in monitor.dependencies(conn) if r["component"] == "usage_stream")["last_state"]
        == "healthy"
    )
    assert verify_audit(conn.execute("SELECT * FROM audit_events ORDER BY seq").fetchall())
    timings = monitor.metrics(conn, [])
    assert timings["detection_samples"] == timings["assessment_samples"] == 2
    assert timings["mean_detection_seconds"] >= 61
    assert timings["mean_assessment_ms"] > 0
    # Shifting the synthetic event calendar must never change elapsed processing times.
    original = monitor.processing_metrics(conn)
    with conn.transaction(force_rollback=True):
        conn.execute("UPDATE transactions SET occurred_at=occurred_at-interval '7 days' WHERE id='T011'")
        shifted = monitor.processing_metrics(conn)
        assert shifted["mean_event_arrival_seconds"] > original["mean_event_arrival_seconds"]
        assert shifted["mean_detection_seconds"] == original["mean_detection_seconds"]
        assert shifted["mean_assessment_ms"] == original["mean_assessment_ms"]


def test_s5_business_numbers_distinguish_losses_from_recovery(monitoring):
    conn, _, _ = monitoring
    base = monitor.metrics(conn, [])
    assert base["complaint_count"] == 5000 and base["open_incidents"] == 5
    assert base["outstanding_paise"] == 469900 and base["recovered_revenue_paise"] == 0
    assert base["at_risk_revenue_paise"] == 35000 and base["mean_detection_seconds"] is None
    conn.execute("""
        INSERT INTO mediation_events(id,transaction_id,status,occurred_at,batch_id)
        SELECT 'S5-FORWARD','M9','forwarded','2026-12-11 00:36:00+00',batch_id
        FROM mediation_events WHERE transaction_id='M9' AND status='received'
    """)
    conn.execute("""
        INSERT INTO ocs_postings(id,transaction_id,kind,amount_paise,posted_at)
        VALUES ('S5-LATE-DEBIT','M9','debit',8000,'2026-12-11 00:37:00+00')
    """)
    recovered = monitor.metrics(conn, [])
    assert recovered["recovered_revenue_paise"] == 8000 and recovered["at_risk_revenue_paise"] == 27000
    assert recovered["outstanding_paise"] == base["outstanding_paise"]


def test_s5_http_trace_shared_across_intake_worker_ai_and_approval(monitoring, monkeypatch):
    conn, tmp_path, dsn = monitoring
    for key in ("P9_DATABASE_URL_FILE", "OPENAI_API_KEY", "P9_CHROMA_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("P9_DATABASE_URL", dsn)
    monkeypatch.setenv("P9_INBOX", str(tmp_path))
    monkeypatch.setenv("P9_TIMING", "1")
    monkeypatch.setenv("P9_LIVE_SMOKE", "0")
    app = create_app()
    accounts = json.loads((tmp_path / "accounts.json").read_text())
    ops, ra, finance = [
        Trial(TestClient(app), user, accounts[user]) for user in ("operator", "analyst", "controller")
    ]
    filename, checksum = usage_file(conn, tmp_path, "T011")
    intake = expect(
        ops.send(
            "/imports",
            {
                "source": "usage",
                "object_ref": filename,
                "hash": checksum,
                "expected_rows": 1,
            },
        ),
        202,
    )
    assert ops.get("/ops")["metrics"]["stream_pending"] == 1
    with conn.transaction():
        assert monitor.drain_one(conn)["batch_id"] == intake["id"]
    incident = action(ra, "INC-42", "confirm")
    response = ra.send("/explain", {"scope_id": "INC-42", "question": "What changed in deployment?"})
    assert response.headers["server-timing"].startswith("postgres;dur=")
    assert float(response.headers["server-timing"].split("=")[1]) > 0
    answer = expect(response)
    assert answer["status"] == "answer" and answer["citations"]
    rollback = propose(ra, "INC-42", "rollback", incident["version"])
    rollback = approve(finance, approve(ops, rollback))
    expect(execute_request(ops, rollback))
    s5 = ops.get("/ops")
    flow = digest("flow/INC-42")[:24]
    actions = {event["action"] for event in s5["audit"] if flow in event["flows"]}
    assert {
        "source.intake",
        "assessment.run",
        "alarm.correlate",
        "incident.associate",
        "copilot.explain",
        "adjustment.propose",
        "adjustment.approve",
        "adjustment.execute",
    } <= actions
    assert s5["metrics"]["stream_completed"] == 1 and s5["metrics"]["detection_samples"] == 1
    assert s5["metrics"]["copilot_samples"] == 1
    assert s5["metrics"]["ai_requests"] == 0
    assert s5["metrics"]["confirm_to_recovery_samples"] == 0
    assert s5["metrics"]["association_to_confirm_samples"] == 1
    assert s5["metrics"]["alarm_to_association_samples"] == 1
    assert action(ops, "INC-42", "recover")["recovery_verified"]
    conn.execute("SET TIME ZONE 'Asia/Kolkata'")
    result = report(conn, None)
    assert result["rollback"]["release_to_verification_seconds"] is None
    assert result["metrics"]["confirm_to_recovery_samples"] == 1
    assert result["metrics"]["alarm_to_rollback_samples"] == 1
    assert result["metrics"]["mean_confirm_to_relief_seconds"] is None


def test_ai_cost_and_http_denominators():
    attempts = [
        {"endpoint": "embeddings", "input_tokens": None, "output_tokens": None, "total_tokens": 30},
        {"endpoint": "responses", "input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
    ]
    rates = {
        "P9_EMBED_USD_PER_MTOK": "0.02",
        "P9_LUNA_INPUT_USD_PER_MTOK": "3",
        "P9_LUNA_OUTPUT_USD_PER_MTOK": "10",
    }
    metrics = monitor.ai_metrics(attempts, env=rates)
    assert metrics == {"ai_requests": 2, "ai_tokens": 150, "ai_cost_usd": 0.0005006, "ai_priced_attempts": 2}
    assert monitor.ai_metrics(attempts, env={})["ai_cost_usd"] is None
    assert (
        monitor.ai_metrics(attempts, env={**rates, "P9_LUNA_OUTPUT_USD_PER_MTOK": "inf"})["ai_cost_usd"]
        is None
    )
    current = [
        {"status": 200, "duration_ms": 20, "route": "/explain"},
        {"status": 500, "duration_ms": 40, "route": "/explain"},
        {"status": 200, "duration_ms": 6, "route": "/incidents"},
        {"status": 403, "duration_ms": 5, "route": "/ops"},
    ]
    assert monitor.http_metrics(current) == {
        "requests": 4,
        "errors": 1,
        "server_error_rate_pct": 25.0,
        "p50_ms": 6,
        "p95_ms": 40,
        "copilot_samples": 2,
        "copilot_p95_ms": 40,
    }


def test_s5_incomplete_partner_statement_does_not_count_estimated_loss(monitoring):
    conn, _, _ = monitoring
    baseline = monitor.metrics(conn, [])
    conn.execute("UPDATE partner_settlement_facts SET statement_final=false WHERE transaction_id IS NOT NULL")
    after = monitor.metrics(conn, [])
    assert after["at_risk_revenue_paise"] == baseline["at_risk_revenue_paise"] - 12000
    assert after["recovered_revenue_paise"] == 0


def test_workflow_clocks_require_matching_verified_milestones():
    release = datetime(2026, 12, 14, tzinfo=timezone.utc)
    stamps = {
        "alarm.correlate": release + timedelta(seconds=45),
        "incident.associate": release + timedelta(seconds=60),
        "incident.confirm": release + timedelta(seconds=240),
        "incident.recover": release + timedelta(seconds=900),
        "incident.reconcile": release + timedelta(seconds=1200),
    }
    incident = {
        "id": "INC-42",
        "recovery_verified": True,
        "rollback_done": True,
        "reconciled": True,
        "gross_overcharge_paise": 500000,
        "outstanding_paise": 0,
    }
    results = monitor.workflow_metrics([incident], {"INC-42": stamps})
    assert results["mean_alarm_to_association_seconds"] == 15
    assert results["mean_association_to_confirm_seconds"] == 180
    assert results["mean_confirm_to_recovery_seconds"] == 660
    assert results["mean_alarm_to_rollback_seconds"] == 855
    assert results["mean_confirm_to_relief_seconds"] == 960
    assert rollback_observation(incident, stamps, release)["release_to_verification_seconds"] == 900
    with pytest.raises(ValueError):
        rollback_observation(incident, stamps, release.replace(tzinfo=None))
    with pytest.raises(ValueError):
        rollback_observation(incident, stamps, release + timedelta(seconds=100))
    incident.update(recovery_verified=False, reconciled=False)
    reset = monitor.workflow_metrics([incident], {"INC-42": stamps})
    assert reset["confirm_to_recovery_samples"] == reset["confirm_to_relief_samples"] == 0
    assert reset["mean_alarm_to_rollback_seconds"] is None


def test_component_observations_are_request_local_and_opt_in():
    with monitor.collect_timings(True) as first:
        with monitor.time_component("bge"):
            pass
        with monitor.collect_timings(False) as disabled:
            with monitor.time_component("llm"):
                pass
            assert disabled is None
        with monitor.collect_timings(True) as second:
            with monitor.time_component("chroma"):
                pass
    assert list(first) == ["bge"] and list(second) == ["chroma"]
