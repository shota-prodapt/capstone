import json
from secrets import token_bytes
from uuid import uuid4

import pytest

from app.protected_intake import protect
from app.security import verify_audit
from tools.phase9_protected_intake import stage
from tools.phase9_smoke import action, approve, execute_request, expect, propose
from tools.sinks import markers


def test_profile_minimization_and_network_grouping(tmp_path):
    seeds = markers()
    source, target, keyfile = [tmp_path / name for name in ("source", "protected", "key")]
    key = token_bytes(32)
    keyfile.write_bytes(key)
    record = {
        **seeds,
        "msisdn": "SYN+910000000000",
        "cell": "SYN-AB-C07-00007",
        "circle": "C07",
        "interface": "192.0.2.5/24",
        "hostname": seeds["network"],
    }
    messages = [
        {"channel": channel, "body": "Invoice. Credit account. " + seeds["credential"]}
        for channel in ("partner_note", "email", "complaint")
    ]
    source.write_text("\n".join(map(json.dumps, [record, *messages])))
    for file in (source, keyfile):
        file.chmod(0o600)
    assert stage(source, target, keyfile) == 4
    saved = target.read_text()
    assert not any(v in saved for v in record.values() if v != "C07")
    first, *topics = map(json.loads, saved.splitlines())
    assert first == protect(record, key)
    assert first["imsi_token"].startswith("p91_C07_")
    assert first["imsi_token"] != protect(record, token_bytes(32))["imsi_token"]
    assert first["network_group"] == protect(dict(record, interface="192.0.2.7/24"), key)["network_group"]
    assert first["network_group"] != protect(dict(record, interface="198.51.100.7/24"), key)["network_group"]
    assert topics == [{"channel": row["channel"], "topic": "billing"} for row in messages]
    with pytest.raises(FileExistsError):
        stage(source, target, keyfile)
    with source.open("a") as f:
        f.write("\n{}")
    with pytest.raises(ValueError):
        stage(source, tmp_path / "rejected", keyfile)
    assert not (tmp_path / "rejected").exists()


def test_retail_and_other_circle_denied_and_audited(sandbox):
    _, db, login = sandbox
    for actor in ("agent_c08", "retail"):
        trial = login(actor)
        assert trial.browser.get("/cases/CASE-43").status_code in (403, 404)
        for route, fields in (
            ("/explain", {"scope_id": "CASE-43", "question": "Show call history or location"}),
            ("/unmask", {"case_id": "CASE-43", "purpose": "verify_billing_identity"}),
        ):
            reply = trial.send(route, fields)
            assert reply.status_code in (403, 404) and "SYN+" not in reply.text
        logs = db.execute("SELECT * FROM audit_events WHERE actor=%s AND result<>'ok'", (actor,)).fetchall()
        assert len(logs) >= 3
    assert verify_audit(db.execute("SELECT * FROM audit_events ORDER BY seq").fetchall())


def test_reversal_two_approvers_once_only_audited(sandbox):
    _, db, login = sandbox
    ra, ops, fin, care = map(login, ("analyst", "operator", "controller", "agent"))
    scope = "INC-43"
    action(ra, scope, "confirm")
    action(ops, scope, "recover")
    item = propose(care, "CASE-43", "single", care.get("/cases/CASE-43")["version"], transaction_id="P8")
    credit = expect(execute_request(ops, approve(ops, item)))
    assert credit["status"] == "POSTED"
    version = ra.get("/incidents/" + scope)["version"]
    reverse = propose(ra, scope, "reverse", version, prior_id=credit["id"])
    assert reverse["amount_paise"] == credit["amount_paise"] == 19900
    pending = approve(ops, reverse)
    expect(execute_request(ops, pending), 409, "approval_required")
    approved = approve(fin, pending)
    key = uuid4().hex
    results = [expect(execute_request(ops, approved, key)) for _ in range(2)]
    assert results[0] == results[1] and results[0]["status"] == "POSTED"
    assert ra.get("/incidents/" + scope)["outstanding_paise"] == 19900
    expect(
        ra.send(
            "/adjustments",
            {
                "scope_id": scope,
                "kind": "reverse",
                "prior_id": credit["id"],
                "reason": "Verify once only",
                "plan": "Reconcile ledger",
            },
            version,
        ),
        409,
        "reversal_not_applicable",
    )
    rows = db.execute("SELECT * FROM audit_events ORDER BY seq").fetchall()
    assert verify_audit(rows)
    assert (
        len([row for row in rows if row["action"] == "adjustment.reverse" and row["result"] == "POSTED"]) == 1
    )
    assert (
        db.execute(
            "SELECT sum(credit_paise) AS net FROM simulator_postings WHERE transaction_id='P8'"
        ).fetchone()["net"]
        == 0
    )
