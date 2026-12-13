"""End-to-end authorization and local operations checks on isolated disposable schemas."""
import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import monitor
from app.bootstrap import initialize
from app.main import create_app
from app.security import verify_audit
from tools.phase9_smoke import Trial, action, approve, execute_request, expect, propose


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    base = os.getenv("P9_TEST_DATABASE_URL")
    if not base:
        pytest.skip("P9_TEST_DATABASE_URL required")
    name = "controls_" + uuid4().hex
    dsn = make_conninfo(base, options=f"-c search_path={name}")
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            path = tmp_path / "accounts.json"
            initialize(dsn, path)
            accounts = json.loads(path.read_text())
            monkeypatch.delenv("P9_DATABASE_URL_FILE", raising=False)
            monkeypatch.delenv("P9_CHROMA_URL", raising=False)
            monkeypatch.setenv("P9_DATABASE_URL", dsn)
            monkeypatch.setenv("P9_LIVE_SMOKE", "0")
            app = create_app()

            def login(user):
                return Trial(TestClient(app), user, accounts[user])

            with psycopg.connect(dsn, row_factory=dict_row, autocommit=True) as db:
                yield app, db, login
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


def test_existing_cases_grants_vault_region_and_live_revocation(sandbox):
    app, db, login = sandbox
    care, ops, ra = map(login, ("agent", "operator", "analyst"))
    db.execute("""INSERT INTO bill_cases VALUES ('CASE-OTHER','INC-42','T012','care'),
                ('CASE-OUTSIDE','INC-45','PARTNER1','care')""")
    db.execute("""INSERT INTO case_access(case_id,username) VALUES ('CASE-OTHER','operator'),('CASE-OUTSIDE','agent')""")
    assert care.get("/cases/CASE-43")["can_unmask"]
    for key in ("CASE-OTHER", "CASE-OUTSIDE"):
        care.get("/cases/" + key, 404)
        expect(care.send("/explain", {"scope_id": key, "question": "Explain bill"}), 404)
    payload = {"case_id": "CASE-43", "purpose": "verify_billing_identity"}
    r = care.send("/unmask", payload)
    assert expect(r)["display"].startswith("SYN+") and r.headers["cache-control"] == "no-store"
    assert "SYN+" not in str(care.get("/cases/CASE-43"))
    expect(care.send("/unmask", {**payload, "case_id": "CASE-42"}), 403)
    expect(care.send("/unmask", {**payload, "purpose": "other"}), 403)
    action(ra, "INC-43", "confirm")
    action(ops, "INC-43", "recover")
    item = propose(care, "CASE-43", "single", care.get("/cases/CASE-43")["version"], transaction_id="P8")
    db.execute("UPDATE case_access SET active=false WHERE case_id='CASE-43'")
    approve(ops, item, 404)
    assert not care.get("/adjustments")["items"]
    expect(care.send("/unmask", payload), 404)
    expect(care.send("/search", {"scope_id": "CASE-43", "query": "Duplicate"}), 404)
    db.execute("UPDATE case_access SET active=true WHERE case_id='CASE-43'")
    item = approve(ops, item)
    db.execute("UPDATE case_access SET active=false WHERE case_id='CASE-43'")
    expect(execute_request(ops, item), 404)
    db.execute("UPDATE staff SET generation=generation+1 WHERE username='agent'")
    care.get("/cases/CASE-42", 401)
    records = db.execute("SELECT * FROM audit_events ORDER BY seq").fetchall()
    assert verify_audit(records) and "SYN+" not in str(records)
    assert any(e["target"] == "SUB-00103" and e["action"].startswith("unmask.") for e in records)
    assert not db.execute("SELECT * FROM simulator_postings").fetchall()


def test_window_counts_and_assessment_replays_are_scoped(sandbox):
    _, db, login = sandbox
    ra, fin = login("analyst"), login("controller")
    db.execute("""INSERT INTO alarms(id,circle,kind,occurred_at,evidence_id)
        VALUES ('late','C07','background_operational','2026-12-10 00:35:00+00','control')""")
    for actor, count in ((ra, 160), (fin, 147)):
        assert actor.get("/incidents")["alarm_count"] == actor.get("/incidents/INC-42")["window_alarm_count"] == count
        assert actor.get("/incidents?circle=C07")["alarm_count"] == 120
    body = {"batch_id": "seed:usage", "rule_version": "ra-v1"}
    assert len(expect(ra.send("/runs", body, key="first"), 202)["incidents"]) == 5
    db.execute("UPDATE staff SET circle='C08' WHERE username='analyst'")
    for key in ("first", "next"):
        result = expect(ra.send("/runs", body, key=key), 202)
        assert [r["incident_id"] for r in result["incidents"]] == ["INC-43"]
        assert {c["circle"] for c in result["detected_clusters"]} == {"C08"}
    action(ra, "INC-43", "confirm")
    events = login("operator").get("/ops")["audit"]
    run = next(e for e in events if e["action"] == "assessment.run")
    confirmed = next(e for e in events if e["action"] == "incident.confirm")
    assert set(run["flows"]) & set(confirmed["flows"])


def test_restricted_sections_and_length(sandbox):
    _, db, login = sandbox
    partner, security, ra = map(login, ("partner", "security", "analyst"))
    ok = expect(partner.send("/explain", {"scope_id": "INC-45", "question": "Partner settlement?"}))
    assert ok["status"] == "answer" and ok["citations"][0]["id"] == "SETTLEMENT"
    denied = expect(partner.send("/explain", {"scope_id": "INC-45", "question": "Call history and location?"}))
    assert denied["status"] == "denied" and not denied["citations"]
    body = {"scope_id": "INC-46", "query": "investigation notes"}
    assert expect(security.send("/search", body))["citations"][0]["id"] == "RESTRICTED"
    assert not expect(ra.send("/search", body))["citations"]
    expect(ra.send("/search", {**body, "query": "x"*351}), 422)
    assert db.execute("SELECT count(*) n FROM audit_events WHERE result='denied'").fetchone()["n"] >= 2


def test_luna_three_failures_ack_reset_and_recovery(sandbox, monkeypatch):
    app, db, login = sandbox
    ops, ra = login("operator"), login("analyst")
    def unavailable(*args, **kwargs):
        return {"status": "hold", "dependencies": {"llm": "unavailable"}}
    monkeypatch.setattr(app.state.copilot, "explain", unavailable)
    for n in (1, 2, 3):
        expect(ra.send("/explain", {"scope_id": "INC-42", "question": "What changed?"}))
        assert len(ops.get("/ops")["alerts"]) == int(n == 3)
    alert = ops.get("/ops")["alerts"][0]
    assert alert["id"] == "OPS-LUNA" and alert["delivered"]
    now = datetime.now(timezone.utc)
    def probe(t, state="healthy"):
        with db.transaction():
            monitor.sample(db, app.state.boundary, "llm", state, now=now+timedelta(seconds=t))
    probe(0)
    probe(29)
    assert ops.get("/ops")["alerts"][0]["successes"] == 1
    probe(30, "unavailable")
    for t in (31, 61, 91):
        probe(t)
    assert ops.get("/ops")["alerts"][0]["status"] == "RESOLVED"
    assert len(db.execute("SELECT * FROM alert_delivery WHERE alert_id='OPS-LUNA'").fetchall()) == 3


def test_balance_mismatch_stops_posting_until_retested_and_independently_resolved(sandbox):
    app, db, login = sandbox
    ops, fin, sec = map(login, ("operator", "controller", "security"))
    db.execute("UPDATE simulator_balances SET balance_paise=balance_paise+1 WHERE transaction_id='T100'")
    item = ops.get("/ops")["alerts"][0]
    assert item["severity"] == "P1" and not sec.get("/ops")["alerts"]
    route = "/ops/alerts/" + item["id"]
    body = {"reason": "Independent synthetic control"}
    ack = expect(ops.send(route + "/ack", body, item["version"]))
    assert ack["status"] == "ACK" and monitor.blocked(db, "balance_integrity")
    expect(ops.send(route + "/resolve", body, ack["version"]), 403)
    expect(fin.send(route + "/resolve", body, ack["version"]), 409)
    db.execute("UPDATE simulator_balances SET balance_paise=balance_paise-1 WHERE transaction_id='T100'")
    now = datetime.now(timezone.utc)
    for offset in (0, 30, 60):
        with db.transaction():
            assert monitor.balances_ok(db)
            monitor.sample(db, app.state.boundary, "balance_integrity", "healthy", now=now+timedelta(seconds=offset))
    assert monitor.blocked(db, "balance_integrity")
    assert expect(fin.send(route + "/resolve", body, ack["version"]))["status"] == "RESOLVED"
    assert not monitor.blocked(db, "balance_integrity")
