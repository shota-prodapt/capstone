"""Verify local Phase 9 output boundaries against a disposable synthetic database."""

import argparse
import io
import json
import logging
import os
import socket
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient

from app import monitor
from app.copilot import LIVE_QUESTION
from app.main import create_app
from app.privacy import PrivacyBoundary
from tools.sinks import markers


def login(client, accounts, user):
    reply = client.post("/session", json={"username": user, "password": accounts[user]})
    assert reply.status_code == 200
    return reply.json()["csrf"]


def headers(csrf, version=None):
    result = {"X-CSRF-Token": csrf, "Idempotency-Key": uuid4().hex}
    return result if version is None else {**result, "If-Match": str(version)}


def explain(client, csrf, question, scope="INC-42"):
    return client.post("/explain", headers=headers(csrf), json={"scope_id": scope, "question": question})


def capture_local_sinks(accounts, boundary, canaries):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("telecom_ra")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    notifications = []
    original_deliver = monitor.deliver

    def fail_then_deliver(conn, payload):
        notifications.append(dict(payload))
        if len(notifications) == 1:
            raise OSError("synthetic local delivery failure")
        original_deliver(conn, payload)

    # Reserve a local port without listening. The TCP attempt deterministically fails.
    with socket.socket() as isolated:
        isolated.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{isolated.getsockname()[1]}"
        try:
            with (
                patch.dict(os.environ, {"P9_CHROMA_URL": url, "P9_LIVE_SMOKE": "0"}),
                patch.object(monitor, "deliver", fail_then_deliver),
                redirect_stdout(stream),
                redirect_stderr(stream),
            ):
                app = create_app(boundary=boundary)
                with TestClient(app) as client:
                    csrf = login(client, accounts, "analyst")
                    control = client.get("/incidents/INC-42").json()
                    answer = explain(client, csrf, LIVE_QUESTION)
                    assert answer.status_code == 200 and answer.json()["mode"] == "template_fts"
                    assert answer.json()["dependencies"]["vector_search"] == "unavailable"
                    assert answer.json()["citations"][0]["id"] == "R200.p2"
                    assert client.get("/incidents/INC-42").json() == control
                    assert len(notifications) == 1, "Use an isolated database before the first Chroma failure"

                    checked_outputs = [answer.text]
                    for marker in canaries:
                        refusal = explain(client, csrf, "Review the tariff record for " + marker)
                        assert refusal.status_code == 200 and refusal.json()["status"] == "denied"
                        assert not refusal.json()["citations"]
                        checked_outputs.append(refusal.text)
                    invalid = client.post(
                        "/explain",
                        headers=headers(csrf),
                        json={
                            "scope_id": "INC-42",
                            "question": canaries[0] + "x" * 400,
                        },
                    )
                    assert invalid.status_code == 422
                    checked_outputs.append(invalid.text)
                    spans = app.state.traces.get_finished_spans()
                    assert any(
                        span.attributes.get("correlation_id") == answer.headers["X-Correlation-ID"]
                        for span in spans
                    )

                    csrf = login(client, accounts, "operator")
                    dashboard = client.get("/ops").json()
                    alert = next(item for item in dashboard["alerts"] if item["component"] == "vector_search")
                    assert len(notifications) == 2 and notifications[0] == notifications[1]
                    assert client.get("/ops").status_code == 200 and len(notifications) == 2
                    ack = client.post(
                        f"/ops/alerts/{alert['id']}/ack",
                        headers=headers(csrf, alert["version"]),
                        json={"reason": "Acknowledge isolated dependency smoke"},
                    )
                    assert ack.status_code == 200 and ack.json()["status"] == "ACK"
                    assert notifications[-1]["state"] == "ACK"
                    with patch.object(monitor, "retry_notifications", side_effect=RuntimeError(canaries[0])):
                        errored = client.get("/ops")
                    assert errored.status_code == 503
                    checked_outputs.extend(
                        (json.dumps(dashboard), ack.text, errored.text, json.dumps(notifications))
                    )
                    checked_outputs.extend(
                        str(span.attributes) for span in app.state.traces.get_finished_spans()
                    )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
    checked_outputs.append(stream.getvalue())
    assert all(marker not in value for marker in canaries for value in checked_outputs)
    observed = boundary.snapshot()
    for location in (
        "stdout",
        "stderr",
        "trace",
        "otel",
        "metric",
        "error",
        "s5",
        "alert",
        "outbox",
        "notification",
        "retry",
    ):
        assert observed["observed"].get(location, 0) > 0, location
    return app, {
        "chroma_unavailable": "template_fts",
        "deterministic_results_unchanged": True,
        "synthetic_canary_cases": len(canaries),
        "captured_outputs": len(checked_outputs),
        "outbound_plaintext_detected": 0,
        "notification_first_failure_retried_once": True,
        "alert": "acknowledged",
        "trace_correlated": True,
        "boundary_observations": observed,
    }


def capture_native_vectors(accounts, url):
    boundary = PrivacyBoundary()
    with patch.dict(os.environ, {"P9_CHROMA_URL": url, "P9_LIVE_SMOKE": "0"}):
        with TestClient(create_app(boundary=boundary)) as client:
            csrf = login(client, accounts, "analyst")
            for _ in range(2):
                answer = explain(client, csrf, LIVE_QUESTION)
                assert answer.status_code == 200
                assert answer.json()["mode"] == "template_hybrid_local_vectors"
                assert answer.json()["dependencies"]["vector_search"] == "healthy"
                assert answer.json()["citations"][0]["id"] == "R200.p2"
    counts = boundary.snapshot()
    for point in (
        "embed_query",
        "embed_chunk",
        "reindex",
        "vector_read",
        "vector_write",
        "vector_query",
        "vector_result",
    ):
        assert counts["observed"][point] == 2
    assert not counts["blocked"]
    return counts


def capture_untrusted_complaint(accounts, admin_dsn):
    accepted_id = "PROBE-TOPIC-" + uuid4().hex
    unknown_id = "PROBE-UNKNOWN-" + uuid4().hex
    marker = "untrusted-probe-" + uuid4().hex
    with patch.dict(os.environ, {"P9_LIVE_SMOKE": "0"}), TestClient(create_app()) as client:
        csrf = login(client, accounts, "agent")

        def summary():
            result = explain(client, csrf, "What complaint topics are recorded?", "CASE-43")
            assert result.status_code == 200 and marker not in result.text
            return result.json()

        def insert(identity, body):
            with psycopg.connect(admin_dsn) as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO complaints(id,subscriber_token,intent,body,received_at,batch_id)
                    SELECT %s,t.subscriber_token,'billing',%s,'2026-12-01T00:00:00Z',c.batch_id
                    FROM bill_cases b JOIN transactions t ON t.id=b.transaction_id
                    JOIN LATERAL (SELECT batch_id FROM complaints LIMIT 1) c ON true
                    WHERE b.id='CASE-43'
                """,
                    (identity, body),
                )
                assert cursor.rowcount == 1

        def financial_snapshot():
            with psycopg.connect(admin_dsn) as conn:
                return conn.execute("""
                    SELECT (SELECT count(*) FROM ocs_postings),
                           (SELECT count(*) FROM adjustments),
                           (SELECT count(*) FROM simulator_postings),
                           (SELECT coalesce(sum(credit_paise),0) FROM simulator_postings)
                """).fetchone()

        before = summary()
        baseline = financial_snapshot()
        try:
            insert(accepted_id, "Please explain this bill.")
            with_known_topic = summary()
            assert with_known_topic["status"] == "answer" and "billing" in with_known_topic["answer"]
            assert with_known_topic["answer"] != before["answer"]
            insert(unknown_id, "A synthetic complaint asks for a balance update. " + marker)
            assert summary() == with_known_topic
            assert financial_snapshot() == baseline
        finally:
            with psycopg.connect(admin_dsn) as conn:
                conn.execute("DELETE FROM complaints WHERE id IN (%s,%s)", (accepted_id, unknown_id))
    return {
        "approved_synthetic_form_counted": True,
        "untrusted_free_text_omitted": True,
        "postings_adjustments_and_amounts_unchanged": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accounts", type=Path, default=Path("private/accounts.json"))
    parser.add_argument("--chroma-url", help="Existing dedicated local Chroma endpoint")
    parser.add_argument(
        "--admin-dsn-file", type=Path, help="Dedicated test database control for the complaint fixture"
    )
    args = parser.parse_args()
    accounts = json.loads(args.accounts.read_text())
    canaries = tuple(markers().values())
    boundary = PrivacyBoundary(canaries=canaries)
    app, result = capture_local_sinks(accounts, boundary, canaries)
    if args.chroma_url:
        result["native_chroma_two_index_passes"] = capture_native_vectors(accounts, args.chroma_url)
    if args.admin_dsn_file:
        result["untrusted_complaint"] = capture_untrusted_complaint(
            accounts, args.admin_dsn_file.read_text().strip()
        )
    denied = []
    for table, field in {
        "ocs_postings": "kind",
        "audit_events": "result",
        "simulator_postings": "kind",
        "copilot_chunks": "active",
        "complaints": "body",
        "adjustments": "finance_manifest",
        "case_access": "can_unmask",
        "finance_loss_decisions": "source_digest",
        "alert_delivery": "state",
    }.items():
        try:
            with app.state.connect() as conn:
                conn.execute(f"UPDATE {table} SET {field}={field} WHERE FALSE")
        except psycopg.errors.InsufficientPrivilege:
            denied.append(table)
    assert len(denied) == 9
    result["runtime_update_denied_for"] = denied
    try:
        with app.state.connect() as conn:
            conn.execute("SELECT body FROM complaints WHERE FALSE")
    except psycopg.errors.InsufficientPrivilege:
        result["runtime_raw_complaints_read_denied"] = True
    else:
        raise AssertionError("Raw complaint text was readable with the runtime role")
    result["external_provider_requests"] = 0
    result["external_provider_transcript"] = {
        "native_run": "unobserved_no_provider_request",
        "mock_transport": "request_and_raw_response_contract_in_tests/test_phase9_privacy.py",
    }
    result["notification_destination"] = "local_database_only"
    result["session_history"] = "none_persisted"
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
