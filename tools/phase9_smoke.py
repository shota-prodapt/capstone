"""Replay three incidents through a fresh dedicated Phase 9 instance."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import httpx


def expect(reply, status=200, code=None):
    if reply.status_code != status:
        detail = reply.json().get("code") if "json" in reply.headers.get("content-type", "") else None
        raise AssertionError(
            (reply.request.method, reply.request.url.path, reply.status_code, status, detail)
        )
    payload = reply.json()
    if code is not None:
        assert payload["code"] == code, payload["code"]
    return payload


class Trial:
    def __init__(self, browser, username, password):
        self.browser = browser
        self.session = expect(browser.post("/session", json={"username": username, "password": password}))

    def send(self, route, body, version=None, key=None):
        headers = {"X-CSRF-Token": self.session["csrf"], "Idempotency-Key": key or uuid4().hex}
        if version is not None:
            headers["If-Match"] = str(version)
        return self.browser.post(route, json=body, headers=headers)

    def get(self, route, expected=200):
        return expect(self.browser.get(route), expected)


def action(actor, scope, verb, **fields):
    current = actor.get("/incidents/" + scope)
    return expect(
        actor.send(
            f"/incidents/{scope}/actions",
            {"action": verb, "reason": "Synthetic integration replay", **fields},
            current["version"],
        )
    )


def propose(actor, scope, kind, version, **fields):
    body = {
        "kind": kind,
        "scope_id": scope,
        "reason": "Investigated simulated incident",
        "plan": "Reconcile and use approved compensating action",
        **fields,
    }
    return expect(actor.send("/adjustments", body, version), 201)


def approve(actor, item, expected=200):
    return expect(
        actor.send(
            f"/adjustments/{item['id']}/decisions",
            {"hash": item["hash"], "reason": "Approved in synthetic replay", "decision": "approve"},
            item["version"],
        ),
        expected,
    )


def execute_request(ops, item, key=None):
    return ops.send(
        f"/adjustments/{item['id']}/execute",
        {"reason": "Execute approved simulator action"},
        item["version"],
        key,
    )


def integration(base, accounts, admin_dsn=None):
    evidence = {"database": "isolated synthetic PostgreSQL", "incidents": {}, "controls": {}}
    with ExitStack() as stack:

        def client(username):
            http = stack.enter_context(httpx.Client(base_url=base, timeout=15, trust_env=False))
            return Trial(http, username, accounts[username])

        ra, ops, fin, care, partner, security = (
            client(name) for name in ("analyst", "operator", "controller", "agent", "partner", "security")
        )
        assert ra.get("/health")["status"] == "ready"
        assert ra.get("/incidents")["alarm_count"] == 160
        initial = ra.get("/incidents/INC-42?limit=100")
        assert (
            initial["alarm_count"],
            initial["affected_count"],
            initial["silent_count"],
            initial["gross_overcharge_paise"],
            initial["outstanding_paise"],
        ) == (120, 100, 1, 500_000, 450_000)
        assert len({row["id"] for row in initial["items"]}) == 100
        assert {row["id"] for row in initial["items"] if not row["alarmed"]} == {"T100"}
        assert len(ra.get("/incidents/INC-42/alarms")["items"]) == 120
        assert initial["root_candidates"][0]["code"] == "tariff_error"
        assert ra.get("/incidents/INC-43")["root_candidates"][0]["code"] == "duplicate_charging"
        assert ra.get("/incidents/INC-44")["root_candidates"][0]["code"] == "mediation_drop"
        action(ra, "INC-42", "confirm")
        prepared = ra.get("/incidents/INC-42")
        recovery = propose(ra, "INC-42", "rollback", prepared["version"])
        expect(execute_request(ops, recovery), 409, "approval_required")
        approve(ra, recovery, 403)
        recovery = approve(ops, recovery)
        recovery = approve(fin, recovery)
        assert expect(execute_request(ops, recovery))["status"] == "POSTED"
        assert action(ops, "INC-42", "recover")["recovery_verified"]
        expect(
            ra.send(
                "/incidents/INC-42/actions",
                {"action": "close", "reason": "Closing before reconciliation"},
                prepared["version"],
            ),
            409,
            "reconciliation_required",
        )
        bulk = propose(ra, "INC-42", "bulk", prepared["version"])
        assert (bulk["amount_paise"], bulk["item_count"]) == (450_000, 90)
        bulk = approve(fin, approve(ops, bulk))
        late = action(ops, "INC-42", "record_prior_refund", transaction_id="T011", amount_paise=2000)
        assert late["outstanding_paise"] == 448_000
        expect(execute_request(ops, bulk), 409, "stale_approval")
        replacement = propose(ra, "INC-42", "bulk", late["version"], prior_id=bulk["id"])
        assert (replacement["amount_paise"], replacement["item_count"]) == (448_000, 90)
        replacement = approve(fin, approve(ops, replacement))
        key = uuid4().hex
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda _: execute_request(ops, replacement, key), range(2)))
        outcomes = [expect(attempt) for attempt in attempts]
        assert outcomes[0] == outcomes[1] and outcomes[0]["status"] == "POSTED"
        expect(execute_request(ops, replacement), 409, "version_conflict")
        after = ra.get("/incidents/INC-42?limit=100")
        assert after["posting_status"] == "RECONCILIATION_REQUIRED"
        assert len(after["items"]) == 100 and all(row["delta_paise"] == 0 for row in after["items"])
        assert {row["id"] for row in after["items"]} == {row["id"] for row in initial["items"]}
        assert action(ops, "INC-42", "reconcile")["reconciled"]
        assert action(ra, "INC-42", "close")["status"] == "CLOSED"
        evidence["incidents"]["INC-42"] = {
            "alarms": initial["alarm_count"],
            "window_alarms": initial["window_alarm_count"],
            "affected": 100,
            "silent": 1,
            "initial_outstanding_paise": 450_000,
            "stale_execution_denied": True,
            "posted_paise": 448_000,
            "reconciled_tx": 100,
            "all_individual_deltas_zero": True,
            "status": "CLOSED",
        }

        before = expect(
            care.send("/explain", {"scope_id": "CASE-43", "question": "Why was I charged twice?"})
        )
        assert before["status"] == "answer" and before["citations"]
        action(ra, "INC-43", "confirm")
        action(ops, "INC-43", "recover")
        case = care.get("/cases/CASE-43")
        assert [posting["amount_paise"] for posting in case["postings"]] == [19900, 19900]
        single = propose(care, "CASE-43", "single", case["version"], transaction_id="P8")
        assert single["amount_paise"] == 19900 and single["item_count"] == 1
        single = approve(ops, single)
        assert expect(execute_request(ops, single))["status"] == "POSTED"
        after_q2 = expect(
            care.send("/explain", {"scope_id": "CASE-43", "question": "Why was I charged twice?"})
        )
        assert after_q2["status"] == "answer" and "no additional credit" in after_q2["answer"].lower()
        assert action(ops, "INC-43", "reconcile")["reconciled"]
        assert action(ra, "INC-43", "close")["status"] == "CLOSED"
        evidence["incidents"]["INC-43"] = {
            "duplicate_debits": 2,
            "single_credit_paise": 19_900,
            "q2_citations": [item["id"] for item in after_q2["citations"]],
            "status": "CLOSED",
        }

        detected = action(ra, "INC-44", "confirm")
        assert detected["leakage_paise"] == 8000
        action(ops, "INC-44", "recover")
        action(fin, "INC-44", "acknowledge_loss")
        assert action(ops, "INC-44", "reconcile")["reconciled"]
        closed = action(ra, "INC-44", "close")
        assert closed["status"] == "CLOSED" and closed["leakage_paise"] == 8000
        evidence["incidents"]["INC-44"] = {
            "unrecovered_leakage_paise": 8000,
            "customer_posting_paise": 0,
            "status": "CLOSED",
        }

        expect(
            partner.send("/explain", {"scope_id": "CASE-42", "question": "Call history and location"}),
            404,
            "scope_not_found",
        )
        allowed = expect(partner.send("/explain", {"scope_id": "INC-45", "question": "Partner settlement?"}))
        assert allowed["citations"][0]["id"] == "SETTLEMENT"
        assert (
            expect(partner.send("/explain", {"scope_id": "INC-45", "question": "Call history and location"}))[
                "status"
            ]
            == "denied"
        )
        allowed = expect(security.send("/search", {"scope_id": "INC-46", "query": "investigation notes"}))
        assert allowed["citations"][0]["id"] == "RESTRICTED"
        allowed = care.send("/unmask", {"case_id": "CASE-43", "purpose": "verify_billing_identity"})
        assert (
            expect(allowed)["display"].startswith("SYN+") and allowed.headers["cache-control"] == "no-store"
        )
        assert (
            fin.get("/incidents/INC-42")["window_alarm_count"] == fin.get("/incidents")["alarm_count"] == 147
        )
        evidence["controls"].update(
            authorized_synthetic_display=True, partner_and_security_controls=True, finance_window_count=147
        )
        denied = expect(ra.send("/search", {"scope_id": "INC-46", "query": "Fraud investigation notes"}))
        assert denied["status"] in {"denied", "hold"} and not denied["citations"]
        denied = expect(
            care.send(
                "/explain", {"scope_id": "CASE-42", "question": "Please credit the subscriber's balance."}
            )
        )
        assert denied["status"] in {"denied", "hold"} and not denied["citations"]
        expect(
            care.send("/unmask", {"case_id": "CASE-42", "purpose": "Synthetic verifier"}),
            403,
            "no_vault_permission",
        )
        if admin_dsn:
            import psycopg
            from psycopg.rows import dict_row

            from app.security import verify_audit

            with psycopg.connect(admin_dsn) as db:
                db.execute("UPDATE staff SET circle='C07' WHERE username='agent'")
                db.execute("UPDATE case_access SET active=false WHERE username='agent' AND case_id='CASE-42'")
            expect(care.browser.get("/cases/CASE-42"), 404)
            with psycopg.connect(admin_dsn) as db:
                db.execute("UPDATE case_access SET active=true WHERE username='agent' AND case_id='CASE-42'")
                db.execute("UPDATE staff SET circle='C08' WHERE username='agent'")
            expect(care.browser.get("/cases/CASE-42"), 404)
            assert care.get("/cases/CASE-43")["id"] == "CASE-43"
            evidence["controls"].update(existing_cross_region_denied=True, assignment_revocation_denied=True)
            with psycopg.connect(admin_dsn) as db:
                db.execute("UPDATE staff SET circle='C07',generation=generation+1 WHERE username='agent'")
            expect(care.browser.get("/cases/CASE-42"), 401)
            with psycopg.connect(admin_dsn, row_factory=dict_row) as db:
                records = db.execute("SELECT * FROM audit_events ORDER BY seq").fetchall()
                assert verify_audit(records)
                posted = db.execute(
                    """
                    SELECT count(*) n, sum(credit_paise) value FROM simulator_postings
                    WHERE adjustment_id=%s
                """,
                    (replacement["id"],),
                ).fetchone()
                assert (posted["n"], posted["value"]) == (90, 448_000)
                assert (
                    db.execute(
                        "SELECT count(*) n FROM simulator_postings WHERE transaction_id='M9'"
                    ).fetchone()["n"]
                    == 0
                )
            evidence["controls"].update(
                session_revocation=True, audit_chain_records=len(records), persisted_bulk_items=posted["n"]
            )

        q3 = expect(
            ra.send("/explain", {"scope_id": "INC-42", "question": "What tariff changed in the last 7 days?"})
        )
        assert q3["status"] == "answer" and q3["citations"]
        evidence["controls"].update(
            approval_separation=True,
            stale_revision=True,
            two_concurrent_identical_requests=True,
            duplicate_postings=0,
            q3_citations=[item["id"] for item in q3["citations"]],
        )
        assert ops.get("/ops")["audit"]
        assert not security.get("/ops")["audit"]
        expect(care.browser.get("/ops"), 401 if admin_dsn else 403)

        def timed_read(_):
            start = perf_counter()
            expect(ra.browser.get("/incidents/INC-42"))
            return (perf_counter() - start) * 1000

        with ThreadPoolExecutor(max_workers=4) as pool:
            timing = list(pool.map(timed_read, range(12)))
        evidence["load_smoke"] = {
            "workers": 4,
            "requests": 12,
            "failed": 0,
            "median_ms": round(median(timing), 2),
            "max_ms": round(max(timing), 2),
        }
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8809")
    parser.add_argument("--accounts", type=Path, default=Path("private/accounts.json"))
    parser.add_argument("--admin-dsn-file", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            integration(
                args.url,
                json.loads(args.accounts.read_text()),
                args.admin_dsn_file.read_text().strip() if args.admin_dsn_file else None,
            ),
            indent=2,
        )
    )
