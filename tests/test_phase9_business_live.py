"""Ordinary business explanations stay authoritative during a bounded Luna verification."""

import json
from contextlib import contextmanager
from typing import Callable

import httpx
import pytest

from app.bill_snapshot import check_proposal
from app.business_grounding import Q2, Q2_SCOPE, Q3, Q3_SCOPE, BusinessAnswer
from app.copilot import (
    DUPLICATE_POLICY,
    DUPLICATE_POSTING,
    LUNA,
    Copilot,
    OpenAILive,
)
from tools.phase9_smoke import expect


def provider_response(request, value, references):
    payload = json.loads(request.content)
    assert request.url.host == "api.openai.com" and request.url.path == "/v1/responses"
    assert payload["model"] == LUNA and payload["store"] is False and payload["max_output_tokens"] == 512
    return httpx.Response(
        200,
        json={
            "model": LUNA,
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps(
                                {
                                    "status": "answer",
                                    "value": value,
                                    "references": references,
                                }
                            ),
                        }
                    ],
                }
            ],
            "usage": {"input_tokens": 30, "output_tokens": 12, "total_tokens": 42},
        },
    )


def test_regular_http_routes_verify_one_attempt_each_on_actual_db(sandbox):
    app, db, login = sandbox
    seen = []

    def transport(request):
        runtime = json.loads(json.loads(request.content)["input"][-1]["content"])
        source_map = {row["id"]: row["facts"] for row in runtime["sources"]}
        encoded = json.dumps(runtime)
        assert Q2 not in encoded and Q3 not in encoded
        assert all(
            word not in encoded for word in ("subscriber_token", "opening_balance", "recharge_history")
        )
        seen.append(set(source_map))
        if "P8" in source_map:
            assert source_map["P8"]["confirmed_purchases"] == 1
            assert source_map["P8"]["total_debit_paise"] == 39800
            return provider_response(request, 19900, ["P8", "D199.p3"])
        assert source_map["C07.change"]["activated_before_event_and_within_cutoff"] is True
        return provider_response(request, "R200-v4", ["C07.change", "T011", "R200.p2"])

    app.state.copilot.business_model = OpenAILive(
        app.state.connect,
        "mock-only",
        transport=httpx.MockTransport(transport),
        boundary=app.state.boundary,
    )
    for actor, scope, question, refs in (
        ("agent", Q2_SCOPE, Q2, {"D199.p3", "P8"}),
        ("analyst", Q3_SCOPE, Q3, {"C07.change", "R200.p2", "T011"}),
    ):
        trial = login(actor)
        data = {"scope_id": scope, "question": question}
        first = expect(trial.send("/explain", data))
        assert first["mode"] == "luna_grounded" and first["llm_verification"] == "verified"
        assert {row["id"] for row in first["citations"]} == refs
        if scope == Q2_SCOPE:
            citation = next(row for row in first["citations"] if row["id"] == "P8")
            assert "Net posted credits total INR 0.00" in citation["excerpt"]
            assert "remaining excess is INR 199.00" in citation["excerpt"]
        repeated = expect(trial.send("/explain", data))
        assert repeated["llm_verification"] == "budget_exhausted"
        assert repeated["mode"].startswith("template_") and repeated["answer"] == first["answer"]
    assert len(seen) == 2
    assert db.execute("SELECT count(*) AS n FROM copilot_live_attempts").fetchone()["n"] == 0
    assert (
        db.execute("SELECT count(*) AS n FROM copilot_business_attempts WHERE outcome='passed'").fetchone()[
            "n"
        ]
        == 2
    )


class Budget:
    def __init__(self):
        self.rows = {}
        self.current = None

    @contextmanager
    def connect(self):
        yield self

    def execute(self, sql, args):
        key = args[-1]
        if "INSERT" in sql:
            self.current = None if key in self.rows else (key,)
            self.rows.setdefault(key, None)
        elif "UPDATE" in sql:
            self.rows[key] = args[0]
        return self

    def fetchone(self):
        return self.current


class ScriptedCopilot(Copilot):
    def _business_answer(self, scope, question, template, **options):
        return BusinessAnswer(
            "The authoritative credit remains INR 199.00.",
            19900,
            {
                "D199.p3": {"per_confirmed_purchase_paise": 19900},
                "P8": {
                    "confirmed_purchases": 1,
                    "total_debit_paise": 39800,
                    "cancelled_paise": 0,
                    "prior_credit_net_paise": 0,
                },
            },
        )

    def _catalog(self, *args):
        return {"policy": DUPLICATE_POLICY, "posting": DUPLICATE_POSTING}, [], False


def _connection_cut(request):
    raise httpx.ReadError("synthetic reset", request=request)


def _timeout(request):
    raise httpx.ReadTimeout("synthetic timeout", request=request)


@pytest.mark.parametrize(
    "transport,status",
    [
        (_connection_cut, "fallback_provider"),
        (_timeout, "fallback_timeout"),
        (
            lambda request: httpx.Response(200, json={"model": LUNA, "unexpected": []}),
            "fallback_invalid_response",
        ),
        (lambda request: provider_response(request, True, ["D199.p3", "P8"]), "fallback_invalid_response"),
        (lambda request: provider_response(request, 19899, ["D199.p3", "P8"]), "fallback_mismatch"),
        (lambda request: provider_response(request, 19900, ["D199.p3"]), "fallback_mismatch"),
    ],
)
def test_default_explanation_is_preserved_on_verification_failures(transport: Callable, status):
    budget = Budget()
    calls = []

    def observe(request):
        calls.append(request.url.path)
        return transport(request)

    model = OpenAILive(budget.connect, "mock-only", transport=httpx.MockTransport(observe))
    copilot = ScriptedCopilot(None, business_model=model)
    answer = copilot.explain(Q2_SCOPE, Q2, authorized=lambda: True)
    assert answer["status"] == "answer" and answer["mode"] == "template_fts"
    assert answer["answer"] == "The authoritative credit remains INR 199.00."
    assert [row["id"] for row in answer["citations"]] == ["D199.p3", "P8"]
    assert answer["llm_verification"] == status and answer["dependencies"]["llm"] == "unavailable"
    assert copilot.explain(Q2_SCOPE, Q2, authorized=lambda: True)["llm_verification"] == "budget_exhausted"
    assert calls == ["/v1/responses"] and budget.rows == {"Q2": status}


def test_authorization_change_after_transport_suppresses_explanation():
    allowed = True

    def transport(request):
        nonlocal allowed
        allowed = False
        return provider_response(request, 19900, ["D199.p3", "P8"])

    budget = Budget()
    model = OpenAILive(budget.connect, "mock-only", transport=httpx.MockTransport(transport))
    result = ScriptedCopilot(None, business_model=model).explain(Q2_SCOPE, Q2, authorized=lambda: allowed)
    assert result["status"] == "denied" and not result["citations"] and result["answer"] is None


def test_changed_source_after_transport_suppresses_explanation(monkeypatch):
    original = ScriptedCopilot._catalog

    def transport(request):
        monkeypatch.setattr(ScriptedCopilot, "_catalog", lambda *args: ({}, [], True))
        return provider_response(request, 19900, ["D199.p3", "P8"])

    budget = Budget()
    model = OpenAILive(budget.connect, "mock-only", transport=httpx.MockTransport(transport))
    assert ScriptedCopilot._catalog is original
    result = ScriptedCopilot(None, business_model=model).explain(Q2_SCOPE, Q2, authorized=lambda: True)
    assert result["status"] == "hold" and result["reason"] == "evidence_changed"
    assert not result["citations"] and result["answer"] is None


def test_shared_frozen_replay_rejects_b06_missing_usage_evidence():
    authority = {"status": "answer", "value": 20000, "citations": [{"id": "R200.p2"}, {"id": "T011"}]}
    incomplete = {"status": "answer", "observed_value": 20000, "observed_reference_ids": ["R200.p2"]}
    assert check_proposal(authority, incomplete) == "deterministic_fallback"
    assert check_proposal(authority, {**incomplete, "observed_reference_ids": ["T011", "R200.p2"]}) == (
        "verified_value_and_references"
    )


def test_offline_billing_follows_posted_credits_and_reversals_without_provider(sandbox):
    _, db, login = sandbox
    care = login("agent")

    def explain():
        return expect(care.send("/explain", {"scope_id": Q2_SCOPE, "question": Q2}))

    assert "remaining excess is INR 199.00" in explain()["answer"]
    db.execute("""
        INSERT INTO ocs_postings(id,transaction_id,kind,amount_paise,posted_at)
        VALUES ('UNIT-OCS-CREDIT','P8','credit',2000,'2026-12-09 00:33:00+00')
    """)
    partial = explain()
    assert "remaining excess is INR 179.00" in partial["answer"]
    assert partial["mode"] == "template_fts"
    p8 = next(row for row in partial["citations"] if row["id"] == "P8")
    assert p8["version"] == "current-ledger"
    assert "Net posted credits total INR 20.00" in p8["excerpt"]
    assert "remaining excess is INR 179.00" in p8["excerpt"]
    assert "SUB-" not in p8["excerpt"] and "UNIT-OCS" not in p8["excerpt"]
    db.execute("""
        INSERT INTO simulator_postings(transaction_id,kind,credit_paise)
        VALUES ('P8','prior_credit',17900)
    """)
    settled = explain()
    assert "No additional credit is due" in settled["answer"]
    p8 = next(row for row in settled["citations"] if row["id"] == "P8")
    assert "Net posted credits total INR 199.00" in p8["excerpt"]
    assert "remaining excess is INR 0.00" in p8["excerpt"]
    db.execute("""
        INSERT INTO ocs_postings(id,transaction_id,kind,amount_paise,posted_at)
        VALUES ('UNIT-OCS-REVERSAL','P8','credit_reversal',2000,'2026-12-09 00:34:00+00')
    """)
    assert "remaining excess is INR 20.00" in explain()["answer"]
    db.execute("""
        INSERT INTO ocs_postings(id,transaction_id,kind,amount_paise,posted_at)
        VALUES ('UNIT-OCS-CANCEL','P8','cancel',19900,'2026-12-09 00:35:00+00')
    """)
    hold = explain()
    assert hold["status"] == "hold" and hold["answer"] is None and hold["citations"] == []
    assert not db.execute("SELECT 1 FROM copilot_business_attempts").fetchall()


def test_reassigned_case_never_uses_catalog_from_previous_transaction(sandbox):
    _, db, login = sandbox
    care = login("agent")
    before = expect(care.send("/explain", {"scope_id": Q2_SCOPE, "question": Q2}))
    assert before["status"] == "answer" and any(doc["id"] == "P8" for doc in before["citations"])
    db.execute("UPDATE bill_cases SET incident_id='INC-42',transaction_id='T011' WHERE id=%s", (Q2_SCOPE,))
    assert care.get("/cases/" + Q2_SCOPE)["transaction_id"] == "T011"
    for path, body in (
        ("/explain", {"scope_id": Q2_SCOPE, "question": Q2}),
        ("/search", {"scope_id": Q2_SCOPE, "query": "duplicate debit"}),
    ):
        reply = care.send(path, body)
        out = expect(reply, 404, "scope_not_found")
        assert "P8" not in reply.text and not out.get("citations") and not out.get("answer")
    assert not db.execute("SELECT 1 FROM copilot_business_attempts").fetchall()


def test_q3_looks_back_seven_days_from_incident_cutoff(sandbox):
    _, db, login = sandbox
    ra = login("analyst")
    body = {"scope_id": Q3_SCOPE, "question": Q3}
    assert expect(ra.send("/explain", body))["status"] == "answer"
    db.execute("""
        INSERT INTO deployments(id,circle,plan,version,paise_per_unit,activated_at,source_ref)
        VALUES ('TIME-WINDOW-FIXTURE','C07','R200','v2',19000,'2026-12-03 00:32:00+00','time-window-control')
    """)
    outside = expect(ra.send("/explain", body))
    assert outside["status"] == "answer" and "R200 v4" in outside["answer"]
    db.execute("""
        UPDATE deployments SET activated_at='2026-12-03 00:36:00+00'
        WHERE id='TIME-WINDOW-FIXTURE'
    """)
    inside = expect(ra.send("/explain", body))
    assert inside["status"] == "hold" and inside["citations"] == []
