"""Local PostgreSQL controls. The schema and synthetic entries always roll back."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import connect, sql
from psycopg.rows import dict_row

from app import data, revenue
from app.security import STAFF, RequestError


@pytest.fixture
def finance():
    url = os.environ.get("P9_TEST_DATABASE_URL")
    if not url:
        pytest.skip("P9_TEST_DATABASE_URL must name a disposable PostgreSQL test database")
    conn = connect(url, row_factory=dict_row)
    try:
        schema = sql.Identifier("finance_test_" + uuid4().hex)
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
        data.install(conn)
        conn.execute((Path(__file__).parents[1] / "app/workflow.sql").read_text())
        data.seed(conn)
        conn.execute("""
            INSERT INTO simulator_balances(transaction_id,balance_paise)
            SELECT t.id,(t.opening_paise-a.actual_paise+a.prior_credit_paise)::bigint
            FROM transactions t JOIN source_assessment a ON a.id=t.id
            WHERE t.incident_id IS NOT NULL AND a.actual_paise IS NOT NULL
        """)
        users = {}
        for username, (role, circle) in STAFF.items():
            users[role] = conn.execute(
                """
                INSERT INTO staff(username,role,circle,password_hash)
                VALUES (%s,%s,%s,'test-only') RETURNING *
            """,
                (username, role, circle),
            ).fetchone()
        yield conn, users
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def committed_finance(finance):
    conn, users = finance
    schema = sql.Identifier(conn.execute("SELECT current_schema() AS name").fetchone()["name"])
    conn.commit()
    try:
        conn.execute(sql.SQL("SET search_path TO {}").format(schema))
        yield conn, users, schema
    finally:
        conn.rollback()
        conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        conn.commit()


def action(finance, scope, role, value, **fields):
    conn, users = finance
    actor = users[role]
    incident = revenue.read_incident(conn, scope, actor, lock=True)
    return revenue.change_incident(
        conn, incident, actor, {"action": value, "reason": "Synthetic finance control", **fields}
    )


def propose(finance, scope, kind, **fields):
    conn, users = finance
    actor = users["care" if kind == "single" else "ra"]
    incident = revenue.read_incident(conn, scope, actor, lock=True)
    return revenue.propose(
        conn,
        incident,
        actor,
        {
            "kind": kind,
            "reason": "Synthetic finance control",
            "plan": "Validate and reconcile the approved amounts",
            **fields,
        },
    )


def approve(finance, item, *approvers):
    conn, users = finance
    for role in approvers:
        row, incident = revenue.read_adjustment(conn, item["id"], users[role], lock=True)
        item = revenue.decide(
            conn,
            row,
            incident,
            users[role],
            {
                "decision": "approve",
                "hash": item["hash"],
                "reason": "Independent simulation review",
            },
        )
    return item


def execute(finance, item, **fields):
    conn, users = finance
    row, incident = revenue.read_adjustment(conn, item["id"], users["ops"], lock=True)
    return revenue.execute(conn, row, incident, users["ops"], {"reason": "Synthetic execution"}, **fields)


def recover_tariff(finance):
    action(finance, "INC-42", "ra", "confirm")
    rollback = approve(finance, propose(finance, "INC-42", "rollback"), "ops", "finance")
    execute(finance, rollback)
    action(finance, "INC-42", "ops", "recover")


def test_scope_membership_must_match_independent_derivation(finance):
    conn, users = finance
    recover_tariff(finance)
    conn.execute("UPDATE transactions SET incident_id=NULL WHERE id='T100'")
    scope = revenue.read_incident(conn, "INC-42", users["ra"])
    summary = revenue.summary(conn, scope)
    assert summary["affected_count"] == 100 and not summary["scope_confirmed"]
    with pytest.raises(RequestError, match="scope_membership_unresolved"):
        propose(finance, "INC-42", "bulk")
    with pytest.raises(RequestError, match="scope_membership_unresolved"):
        action(finance, "INC-42", "ops", "reconcile")


def test_rollback_snapshot_includes_release_and_evidence(finance):
    conn, _users = finance
    action(finance, "INC-42", "ra", "confirm")
    rollback = approve(finance, propose(finance, "INC-42", "rollback"), "ops", "finance")
    target = rollback["rollback_target"]
    assert (target["circle"], target["plan"], target["from"][1], target["restore"][1]) == (
        "C07",
        "R200",
        "v4",
        "v3",
    )
    conn.execute("UPDATE deployments SET source_ref='new-source-ref' WHERE id='DEP-R200-C07-v4'")
    with pytest.raises(RequestError, match="stale_approval"):
        execute(finance, rollback)


def test_cumulative_limit_includes_committed_credits(finance):
    conn, _users = finance
    recover_tariff(finance)
    conn.execute("UPDATE transactions SET opening_paise=150000 WHERE id='T100'")
    conn.execute(
        "UPDATE simulator_balances SET balance_paise=balance_paise+100000 WHERE transaction_id='T100'"
    )
    first = approve(finance, propose(finance, "INC-42", "bulk"), "ops", "finance")
    assert execute(finance, first)["amount_paise"] == 450000
    conn.execute("""
        INSERT INTO ocs_postings(id,transaction_id,kind,amount_paise,posted_at)
        VALUES ('SECOND-DEBIT','T100','debit',60000,'2026-12-10 00:34:00+00')
    """)
    conn.execute(
        "UPDATE simulator_balances SET balance_paise=balance_paise-60000 WHERE transaction_id='T100'"
    )
    with pytest.raises(RequestError, match="cumulative_simulator_limit"):
        propose(finance, "INC-42", "bulk")


def test_credit_limits_at_exact_boundary_and_distinct_member_count(finance):
    conn, users = finance
    incident = revenue.read_incident(conn, "INC-42", users["ra"], lock=True)
    members = [(f"T{number:03}", 5_000, 0) for number in range(1, 101)]
    revenue.check_credit_limits(conn, incident, "bulk", members)
    with pytest.raises(RequestError, match="cumulative_simulator_limit"):
        revenue.check_credit_limits(conn, incident, "bulk", [(members[0][0], 5001, 0), *members[1:]])
    with pytest.raises(RequestError, match="cumulative_simulator_limit"):
        revenue.check_credit_limits(
            conn, incident, "bulk", [(f"T{number:03}", 1, 0) for number in range(1, 102)]
        )


def test_credit_cap_is_rechecked_at_execution(finance):
    conn, _users = finance
    recover_tariff(finance)
    first = approve(finance, propose(finance, "INC-42", "bulk"), "ops", "finance")
    # Simulate an imported prior active reserve that appeared after approval.
    conn.execute(
        """
        INSERT INTO adjustments(id,incident_id,kind,requestor,requestor_generation,incident_version,
            snapshot,reason,plan,amount_paise,status)
        VALUES (%s,'INC-42','bulk','analyst',1,2,'test-reservation','Test original approved reserve',
            'Imported reserve',50001,'PENDING_OPS')
    """,
        (uuid4(),),
    )
    conn.execute("""
        INSERT INTO adjustment_items
        SELECT id,'T001',50001 FROM adjustments WHERE snapshot='test-reservation'
    """)
    with pytest.raises(RequestError, match="cumulative_simulator_limit"):
        execute(finance, first)


def test_persisted_partial_posting_and_atomic_retry(committed_finance, monkeypatch):
    conn, users, schema = committed_finance
    finance = conn, users
    recover_tariff(finance)
    stale = approve(finance, propose(finance, "INC-42", "bulk"), "ops", "finance")
    action(finance, "INC-42", "ops", "record_prior_refund", transaction_id="T011", amount_paise=2000)
    with pytest.raises(RequestError, match="stale_approval"):
        execute(finance, stale)
    item = approve(finance, propose(finance, "INC-42", "bulk"), "ops", "finance")
    assert item["amount_paise"] == 448000
    original = revenue.add_simulator_balance
    attempts = 0

    def fail_61st(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 61:
            raise RuntimeError("controlled local posting interruption")
        original(*args, **kwargs)

    monkeypatch.setattr(revenue, "add_simulator_balance", fail_61st)
    with pytest.raises(RuntimeError, match="controlled"):
        with conn.transaction():
            execute(finance, item)
    monkeypatch.setattr(revenue, "add_simulator_balance", original)
    assert (
        conn.execute(
            "SELECT count(*) n FROM simulator_postings WHERE adjustment_id=%s", (item["id"],)
        ).fetchone()["n"]
        == 0
    )
    first = execute(finance, item, batch_size=60)
    assert (first["status"], first["posted_item_count"], first["remaining_item_count"]) == (
        "APPROVED",
        60,
        30,
    )
    with pytest.raises(RequestError, match="unresolved_transaction"):
        action(finance, "INC-42", "ops", "reconcile")
    conn.commit()
    with connect(os.environ["P9_TEST_DATABASE_URL"], row_factory=dict_row) as resumed:
        resumed.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
        assert (
            resumed.execute(
                "SELECT count(*) n FROM simulator_postings WHERE adjustment_id=%s", (item["id"],)
            ).fetchone()["n"]
            == 60
        )
        retry = resumed, users
        resumed.execute("UPDATE tariffs SET source_ref='changed-ref' WHERE plan='R200' AND circle='C07'")
        with pytest.raises(RequestError, match="stale_approval"):
            execute(retry, first, batch_size=60)
        assert (
            resumed.execute(
                "SELECT count(*) n FROM simulator_postings WHERE adjustment_id=%s", (item["id"],)
            ).fetchone()["n"]
            == 60
        )
        resumed.execute("UPDATE tariffs SET source_ref='R200.p2' WHERE plan='R200' AND circle='C07'")
        final = execute(retry, first, batch_size=60)
        assert (final["status"], final["posted_item_count"], final["remaining_item_count"]) == (
            "POSTED",
            90,
            0,
        )
        total = resumed.execute(
            """
           SELECT count(DISTINCT transaction_id) n,sum(credit_paise) amount
           FROM simulator_postings WHERE adjustment_id=%s
        """,
            (item["id"],),
        ).fetchone()
        assert total == {"n": 90, "amount": 448000}
        action(retry, "INC-42", "ops", "reconcile")
        assert action(retry, "INC-42", "ra", "close")["status"] == "CLOSED"


def test_independent_wallet_mismatch_blocks_posting(finance):
    conn, _users = finance
    recover_tariff(finance)
    item = approve(finance, propose(finance, "INC-42", "bulk"), "ops", "finance")
    conn.execute(
        "UPDATE subscriber_wallets SET balance_paise=balance_paise+1 WHERE subscriber_token='SUB-00011'"
    )
    with pytest.raises(RequestError, match="subscriber_balance_mismatch"):
        execute(finance, item)


def test_wallet_replays_multiple_transactions_and_recharges(finance):
    conn, _users = finance
    conn.execute("""
        INSERT INTO recharges
        VALUES ('WALLET-RECHARGE','SUB-00103','wallet',5000,10200,15200,
                '2026-12-10 00:01:00+00','seed:recharges')
    """)
    conn.execute("""
        INSERT INTO transactions(id,subscriber_token,circle,plan,occurred_at,arrival_at,service,
             quantity,unit,approved_version,deployed_version,expected_paise,actual_paise,opening_paise,batch_id)
        VALUES ('WALLET-NEXT','SUB-00103','C08','D199','2026-12-10 00:02:00+00','2026-12-10 00:03:00+00',
                'purchase',1,'purchase','v1','v1',19900,1000,15200,'seed:usage')
    """)
    conn.execute("""
        INSERT INTO ocs_postings VALUES ('WALLET-DEBIT','WALLET-NEXT','debit',1000,'2026-12-10 00:03:00+00')
    """)
    action(finance, "INC-43", "ra", "confirm")
    assert action(finance, "INC-43", "ops", "recover")["recovered"]
    single = propose(finance, "INC-43", "single", scope_id="CASE-43", transaction_id="P8")
    assert single["case_id"] == "CASE-43"
    assert (
        conn.execute(
            "SELECT balance_paise FROM subscriber_wallets WHERE subscriber_token='SUB-00103'"
        ).fetchone()["balance_paise"]
        == 14200
    )
    assert execute(finance, approve(finance, single, "ops"))["posted_item_count"] == 1
    assert (
        conn.execute(
            "SELECT balance_paise FROM subscriber_wallets WHERE subscriber_token='SUB-00103'"
        ).fetchone()["balance_paise"]
        == 34100
    )
    assert action(finance, "INC-43", "ops", "reconcile")["reconciled"]


def test_lost_revenue_decision_and_recovery_cannot_carry_to_reopened_version(finance):
    conn, _users = finance
    action(finance, "INC-44", "ra", "confirm")
    action(finance, "INC-44", "ops", "recover")
    action(finance, "INC-44", "finance", "acknowledge_loss")
    assert action(finance, "INC-44", "ops", "reconcile")["reconciled"]
    closed = action(finance, "INC-44", "ra", "close")
    assert closed["leakage_paise"] == 8000 and closed["closure_mode"] == "acknowledged_unrecovered_loss"
    reopened = action(finance, "INC-44", "ra", "reopen")
    assert (
        not reopened["recovery_verified"] and not reopened["loss_acknowledged"] and not reopened["reconciled"]
    )
    assert (
        conn.execute(
            "SELECT count(*) n FROM finance_replay_postings WHERE lane='mediation_forward'"
        ).fetchone()["n"]
        == 1
    )
    action(finance, "INC-44", "ra", "confirm")
    with pytest.raises(RequestError, match="recovery_required"):
        action(finance, "INC-44", "ops", "reconcile")
    with pytest.raises(RequestError, match="reconciliation_required"):
        action(finance, "INC-44", "ra", "close")
    action(finance, "INC-44", "ops", "recover")
    with pytest.raises(RequestError, match="unresolved_transaction"):
        action(finance, "INC-44", "ops", "reconcile")
    action(finance, "INC-44", "finance", "acknowledge_loss")
    action(finance, "INC-44", "ops", "reconcile")
    assert action(finance, "INC-44", "ra", "close")["leakage_paise"] == 8000
    assert (
        conn.execute("SELECT count(DISTINCT incident_version) n FROM finance_loss_decisions").fetchone()["n"]
        == 2
    )


def test_missing_member_blocks_closure_even_after_reconciliation(finance):
    conn, users = finance
    recover_tariff(finance)
    item = approve(finance, propose(finance, "INC-42", "bulk"), "ops", "finance")
    execute(finance, item)
    action(finance, "INC-42", "ops", "reconcile")
    conn.execute("UPDATE transactions SET incident_id=NULL WHERE id='T100'")
    with pytest.raises(RequestError, match="scope_membership_unresolved"):
        action(finance, "INC-42", "ra", "close")
    assert revenue.read_incident(conn, "INC-42", users["ra"])["status"].upper() == "CONFIRMED"


def test_different_incident_plan_invalidates_exact_rollback(finance):
    conn, users = finance
    action(finance, "INC-42", "ra", "confirm")
    item = approve(finance, propose(finance, "INC-42", "rollback"), "ops", "finance")
    approval = revenue.read_incident(conn, "INC-42", users["ra"])
    conn.execute("UPDATE incidents SET plan='D199' WHERE id='INC-42'")
    changed = revenue.read_incident(conn, "INC-42", users["ra"])
    signed = ([], item["reason"], item["plan"], None)
    assert revenue.snapshot(approval, "rollback", *signed) != revenue.snapshot(changed, "rollback", *signed)
    with pytest.raises(
        RequestError, match="scope_membership_unresolved|stale_approval|scope_evidence_unresolved"
    ):
        execute(finance, item)
    assert not conn.execute("SELECT 1 FROM simulator_releases").fetchall()
