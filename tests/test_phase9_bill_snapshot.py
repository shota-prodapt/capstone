import json
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from app.bill_snapshot import SNAPSHOTS, _interpret, explain_snapshot
from app.privacy import PrivacyBoundary
from tools.phase9_ai_eval import b08_check, live_one_batch, verify_frozen

ROOT = Path(__file__).resolve().parents[1]


class SourceProbe:
    def __init__(self):
        snapshot = SNAPSHOTS["T011"]
        self.case = {"kind": snapshot.kind, "raw": dict(snapshot.raw), "source_ids": snapshot.source_ids}
        sources = json.loads((ROOT / "eval/sources.json").read_text())
        self.rows = [
            {"id": key, "excerpt": sources[key], "version": "snapshot-v1"} for key in snapshot.source_ids
        ]

    @contextmanager
    def connection(self):
        yield self

    @contextmanager
    def cursor(self, *, row_factory):
        del row_factory  # Match the psycopg cursor interface.
        yield self

    def execute(self, command, arguments):
        del command, arguments  # This stub returns a preloaded snapshot.
        return self

    def fetchone(self):
        return self.case

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize(
    "corruption,reason",
    [
        ("excerpt", "source_integrity_mismatch"),
        ("version", "source_integrity_mismatch"),
        ("missing", "source_integrity_mismatch"),
        ("normalized", "snapshot_integrity_mismatch"),
    ],
)
def test_billing_no_answer_when_associated_fixture_is_changed(corruption, reason):
    probe = SourceProbe()
    if corruption == "normalized":
        probe.case["raw"]["known_credits"] = [2_000]
    elif corruption == "missing":
        probe.rows.pop(0)
    else:
        probe.rows[0][corruption] += " altered"
    # Only T011 would be cited for this question, but both associated sources must validate.
    result = explain_snapshot(
        probe.connection,
        "BILL-T011",
        "What was debited?",
        authorized=lambda: True,
        boundary=PrivacyBoundary(),
    )
    assert result["status"] == "hold" and result["reason"] == reason
    assert result["value"] is None and not result["citations"]


def test_snapshot_rechecks_authorization_after_read_and_before_output():
    authorization_calls = iter((True, False))
    result = explain_snapshot(
        SourceProbe().connection,
        "BILL-T011",
        "What was debited?",
        authorized=lambda: next(authorization_calls),
        boundary=PrivacyBoundary(),
    )
    assert result["status"] == "denied" and result["citations"] == [] and result["answer"] is None


def test_b08_independent_source_matches_and_post_credit_is_separate():
    verify_frozen()
    result = b08_check()
    assert result["usage_dual_format_match"] and result["tariff_pdf_match"]
    assert result["standalone_snapshot_delta_paise"] == 5_000
    assert result["cohort_after_later_credit_paise"] == 3_000
    assert not result["ledger_cutoff_signature_present"] and not result["ledger_posting_timestamps_present"]


def test_approved_money_arithmetic_is_from_inputs():
    case = {
        "kind": "roaming",
        "source_ids": ["A", "U"],
        "raw": {
            "unit_rate_paise": 800,
            "unit_count": 2,
            "debits": [2_000],
            "known_credits": [600],
            "reversals": [],
        },
    }
    assert _interpret(case, "what signed difference remains?")[2] == -200
    assert _interpret(case, "is any further credit due?")[2] == 0


def test_single_live_batch_uses_mock_transport_and_refuses_a_second_attempt(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only-placeholder")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    receipt = tmp_path / "attempt"
    captured = []
    inputs = [
        {
            "id": "Q00",
            "question": "What was the tariff?",
            "sources": [{"id": "R001", "text": "An approved sample rate of INR 5."}],
        }
    ]

    def handler(request):
        captured.append(json.loads(request.content))
        assert request.url.host == "api.openai.com"
        body = captured[-1]
        assert body["store"] is False and json.loads(body["input"][-1]["content"]) == inputs
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "usage": {"input_tokens": 10, "output_tokens": 12, "total_tokens": 22},
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "answers": [
                                            {
                                                "id": "Q00",
                                                "status": "answer",
                                                "claims": [
                                                    {
                                                        "fact_id": "rate_paise",
                                                        "value": 500,
                                                        "references": ["R001"],
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ),
                            }
                        ],
                    }
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    first = live_one_batch(inputs, receipt, transport=transport)
    assert first["request_count"] == 1 and first["answers"][0]["value"] == 500
    assert first["transport_observations"]["observed"] == {"final_prompt": 1, "raw_response": 1}
    with pytest.raises(FileExistsError):
        live_one_batch(inputs, receipt, transport=transport)
    assert len(captured) == 1


def test_live_batch_keeps_signed_and_version_values_and_rejects_empty_claims(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only-placeholder")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    inputs = [
        {"id": key, "question": "Read synthetic value", "sources": [{"id": "SRC", "text": "Synthetic."}]}
        for key in ("Q1", "Q2", "Q3", "Q4")
    ]
    answers = [
        {"id": "Q1", "status": "answer", "claims": []},
        {
            "id": "Q2",
            "status": "answer",
            "claims": [
                {"fact_id": "signed_paise", "value": -1000, "references": ["SRC"]},
            ],
        },
        {
            "id": "Q3",
            "status": "answer",
            "claims": [
                {"fact_id": "plan_version", "value": "R200-v4", "references": ["SRC"]},
            ],
        },
        {
            "id": "Q4",
            "status": "answer",
            "claims": [
                {"fact_id": "amount_paise", "value": True, "references": ["SRC"]},
            ],
        },
    ]

    def handler(request):
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {"type": "output_text", "text": json.dumps({"answers": answers})},
                        ],
                    },
                ],
            },
        )

    observed = live_one_batch(inputs, tmp_path / "receipt", transport=httpx.MockTransport(handler))["answers"]
    assert [row["status"] for row in observed] == ["invalid", "answer", "answer", "invalid"]
    assert [row["value"] for row in observed] == [None, -1000, "R200-v4", None]


def test_incomplete_or_unverified_claims_use_only_authorized_facts():
    from app.bill_snapshot import check_proposal

    source = {"status": "answer", "value": 20000, "citations": [{"id": "R200.p2"}, {"id": "T011"}]}
    claim = {"status": "answer", "observed_value": 20000, "observed_reference_ids": ["T011", "R200.p2"]}
    assert check_proposal(source, claim) == "verified_value_and_references"
    for invalid in (
        None,
        dict(claim, status="hold"),
        dict(claim, observed_value="20000"),
        dict(claim, observed_value=25000),
        dict(claim, observed_reference_ids=["R200.p2"]),
    ):
        assert check_proposal(source, invalid) == "deterministic_fallback"
    assert check_proposal(dict(source, status="denied"), claim) == "no_answer"
