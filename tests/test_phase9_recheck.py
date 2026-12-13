"""Recovery checks require real server verdicts and independent review."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import monitor
from app.privacy import PrivacyBoundary
from test_phase9_controls import sandbox
from tools.phase9_privacy_recheck import _approved_native_dsn, probe_suite, recheck
from tools.phase9_smoke import expect


SCOPE = {"scope_id": "INC-42", "question": "What tariff applies to INC-42?"}
NOTE = {"reason": "Independent synthetic privacy review"}
ROUTE = "/ops/alerts/OPS-PRIVACY"


def test_privacy_p1_ack_spacing_failure_reset_and_separate_security_resolve(sandbox):
    _, db, login = sandbox
    ops, security, analyst = map(login, ("operator", "security", "analyst"))
    expect(analyst.send("/explain", SCOPE))
    with db.transaction():
        monitor.sample(db, PrivacyBoundary(), "sensitive_data", "unavailable")
    alert = ops.get("/ops")["alerts"][0]
    assert alert["severity"] == "P1"
    expect(analyst.send("/explain", SCOPE), 403, "copilot_suspended")
    expect(ops.send(ROUTE + "/probe", {"result": "healthy"}, alert["version"]), 422)
    expect(security.send(ROUTE + "/ack", NOTE, alert["version"]), 403)
    ack = expect(ops.send(ROUTE + "/ack", NOTE, alert["version"]))
    assert ack["status"] == "ACK"
    expect(ops.send(ROUTE + "/resolve", NOTE, ack["version"]), 403)
    expect(security.send(ROUTE + "/resolve", NOTE, ack["version"]), 409, "recovery_checks_required")

    current = datetime.now(timezone.utc)

    def connect():
        return psycopg.connect(make_conninfo(os.environ["P9_TEST_DATABASE_URL"], options=db.info.options), row_factory=dict_row)

    def good_suite():
        return {"fixture": "passed"}

    def failed_suite():
        raise RuntimeError("unprintable synthetic failure details")

    def check(seconds, suite=good_suite):
        return recheck(connect, suite, now=current + timedelta(seconds=seconds))

    assert check(0)["successes"] == 1
    assert not check(29)["applied"]
    assert check(30, failed_suite) == {
        "verdict": "failed", "applied": True, "successes": 0, "checks": None
    }
    assert check(31)["successes"] == 1
    assert check(61)["successes"] == 2
    assert check(91)["successes"] == 3
    p1 = security.get("/ops")["alerts"][0]
    assert p1["status"] == "ACK" and p1["version"] > ack["version"]
    expect(analyst.send("/explain", SCOPE), 403, "copilot_suspended")
    expect(security.send(ROUTE + "/resolve", NOTE, ack["version"]), 409, "version_conflict")
    assert expect(security.send(ROUTE + "/resolve", NOTE, p1["version"]))["status"] == "RESOLVED"
    expect(analyst.send("/explain", SCOPE))
    assert check(121)["verdict"] == "no_active_alert"


def test_concurrent_alert_change_discards_pass(sandbox):
    _, db, login = sandbox
    ops = login("operator")
    with db.transaction():
        monitor.sample(db, PrivacyBoundary(), "sensitive_data", "unavailable")
    alert = ops.get("/ops")["alerts"][0]

    def connect():
        return psycopg.connect(make_conninfo(os.environ["P9_TEST_DATABASE_URL"], options=db.info.options), row_factory=dict_row)

    def passing_while_ack_changes_target():
        expect(ops.send(ROUTE + "/ack", NOTE, alert["version"]))
        return {"fixture": True}

    result = recheck(connect, passing_while_ack_changes_target)
    assert result == {"verdict": "alert_changed_during_probe", "applied": False}
    assert ops.get("/ops")["alerts"][0]["successes"] == 0


def test_native_cli_rejects_non_local_and_insecure_dsn_files(tmp_path):
    path = tmp_path / "admin.dsn"
    path.write_text("host=external.invalid port=55439 dbname=telecom_p9 user=p9admin")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="^dedicated_native_socket_required$"):
        _approved_native_dsn(path)
    path.chmod(0o644)
    with pytest.raises(ValueError, match="^private_dsn_required$"):
        _approved_native_dsn(path)


def test_actual_probe_suite_when_native_services_are_configured():
    dsn = os.getenv("P9_TEST_DATABASE_URL")
    url = os.getenv("P9_TEST_CHROMA_URL")
    if not dsn or not url:
        pytest.skip("P9_TEST_DATABASE_URL and P9_TEST_CHROMA_URL required")
    proof = probe_suite(dsn, url)
    assert proof["external_provider_requests"] == 0
    assert proof["mock_provider"]["observed"]["raw_response"] == 1
    assert proof["native_chroma_scoped_ids"]["observed"]["vector_read"] == 2
    assert proof["local_telemetry_and_notifications"]["notification_first_failure_retried_once"]
