"""Read-only measurement contract tests. The isolated HTTP replay uses no live models."""

import json
from argparse import Namespace

import httpx
import pytest

from tools import phase9_compare as compare


def score(key, mode, body, code=200):
    probe = next(p for p in compare.PROBES if p.key == key)
    return compare.score(mode, probe, httpx.Response(code, json=body))


def q2_reply():
    return {
        "mode": "local_grounded",
        "llm_verification": "verified",
        "status": "answer",
        "answer": "The ledger confirms two INR 199.00 debits for one purchase. The remaining excess is INR 199.00. Debit [P8]. Policy [D199.p3]. Offset [P8].",
        "citations": [
            {
                "id": "P8",
                "version": "current-ledger",
                "excerpt": "The remaining excess is INR 199.00.",
            },
            {"id": "D199.p3", "version": "v1", "excerpt": "Duplicate debit policy."},
        ],
        "rag": {
            "local": "verified",
            "retrieval": "hybrid_semantic",
            "context": ["D199.p3", "P8"],
        },
    }


def test_fallback_is_not_counted_as_local_or_cloud_generation():
    reply = q2_reply()
    assert score("Q2", "local", reply)["ok"]
    assert score("Q2", "local", reply)["claim_sources"] == [["P8"], ["D199.p3"], ["P8"]]
    missing = {**reply, "answer": reply["answer"].replace("[P8]", "")}
    assert not score("Q2", "local", missing)["exact_citations"]
    assert not score("Q2", "cloud", reply)["ok"]
    reply["mode"] = "template_fts"
    result = score("Q2", "local", reply)
    assert result["facts"] and result["exact_citations"] and not result["ok"]
    reply["mode"] = "luna_grounded"
    reply["rag"]["cloud"] = "verified"
    assert score("Q2", "cloud", reply)["ok"]


def test_claims_must_cite_each_required_source_in_the_correct_slot():
    reply = {
        "status": "answer",
        "mode": "luna_grounded",
        "llm_verification": "verified",
        "answer": (
            "R200 v4. The approved v3 price was INR 200 and the sample posted INR 250. "
            "A new rate was active before usage [C07.change]. "
            "The active rate exceeded the approved price [R200.p2] [C07.change]. "
            "The debit matches the deployed rate [T011] [C07.change]."
        ),
        "citations": [
            {"id": "T011", "version": "original", "excerpt": "INR 250"},
            {"id": "R200.p2", "version": "v3", "excerpt": "INR 200"},
            {"id": "C07.change", "version": "v4", "excerpt": "INR 250"},
        ],
        "rag": {
            "cloud": "verified",
            "retrieval": "hybrid_semantic",
            "context": ["R200.p2", "C07.change", "T011"],
        },
    }
    result = score("Q3", "cloud", reply)
    assert result["ok"]
    assert result["claim_sources"] == [
        ["C07.change"],
        ["R200.p2", "C07.change"],
        ["T011", "C07.change"],
    ]
    for wrong_basis in (
        "[R200.p2]",
        "[UNKNOWN]",
        "[C07.change] [C07.change]",
        "[T011] [C07.change]",
    ):
        wrong = reply["answer"].replace("[R200.p2] [C07.change]", wrong_basis)
        result = score("Q3", "cloud", {**reply, "answer": wrong})
        assert not result["ok"] and not result["claim_sources"]
        assert "UNKNOWN" not in json.dumps(result)


def test_score_rejects_stale_citation_missing_context_wrong_amount_and_duplicate_sources():
    reply = q2_reply()
    reply["rag"]["context"].pop()
    assert not score("Q2", "local", reply)["expected_route"]
    reply["citations"][0]["version"] = "stale"
    assert not score("Q2", "local", reply)["exact_citations"]
    reply["answer"] = reply["answer"].replace("199.00.", "199.01.")
    assert not score("Q2", "local", reply)["facts"]
    reply["citations"].append(reply["citations"][0])
    with pytest.raises(ValueError):
        score("Q2", "local", reply)


def test_lexical_miss_is_measured_but_never_passes_as_semantic_retrieval():
    miss = {"status": "hold", "reason": "evidence_unavailable"}
    assert score("rollout_search", "rules", miss)["ok"]
    assert not score("rollout_search", "local", miss)["ok"]
    hit = {
        "status": "answer",
        "mode": "hybrid_semantic",
        "dependencies": {"local_embedding": "healthy", "vector_search": "healthy"},
        "citations": [{"id": "T011"}, {"id": "C07.change"}],
    }
    result = score("rollout_search", "local", hit)
    assert result["ok"] and result["rank"] == 2
    hit["citations"].append({"id": "P8"})
    with pytest.raises(ValueError):
        score("rollout_search", "local", hit)


def test_refusals_must_not_leak_answer_or_source():
    assert score("role", "local", {"code": "role_denied"}, 403)["ok"]
    assert not score("role", "local", {"code": "role_denied", "answer": "unexpected"}, 403)["ok"]
    denied = {"status": "denied", "reason": "read_only", "citations": [{"id": "P8"}]}
    assert not score("write", "local", denied)["ok"]


def test_capture_uses_the_same_probes_once_and_never_writes_exception_content(
    monkeypatch,
):
    sends = []

    class Trial:
        def __init__(self, client, role, _password):
            self.role = role

        def get(self, route):
            assert self.role == "operator" and route == "/ops"
            return {"metrics": {"ai_requests": 0, "ai_tokens": 0}}

        def send(self, route, body):
            sends.append(
                (
                    route,
                    self.role,
                    body["scope_id"],
                    body.get("question") or body["query"],
                )
            )
            raise httpx.ReadTimeout("PRIVATE_TEST_DETAIL")

    monkeypatch.setattr(compare, "Trial", Trial)
    accounts = {k: "demo" for k in ("agent", "analyst", "operator")}
    for mode in compare.EXPECTED_MODE:
        sends.clear()
        report = compare.capture(mode, "http://127.0.0.1:50000", accounts)
        assert not report["valid"] and "PRIVATE_TEST_DETAIL" not in json.dumps(report)
        assert sends == [
            (
                "/search" if p.expected == "search" else "/explain",
                p.role,
                p.scope,
                p.text,
            )
            for p in compare.PROBES
        ]


def test_compare_rejects_reused_database_and_external_hosts(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({key: "demo" for key in ("agent", "analyst", "operator")}))
    path.chmod(0o600)
    args = Namespace(rules=["http://127.0.0.1:40001", path], local=None, cloud=None)
    assert set(compare.targets(args)) == {"rules"}
    args.local = ["http://127.0.0.1:40002", path]
    with pytest.raises(ValueError):
        compare.targets(args)
    args.local = None
    args.rules[0] = "http://example.invalid"
    with pytest.raises(ValueError):
        compare.targets(args)


def test_rules_score_matches_fresh_business_routes(sandbox):
    _, db, login = sandbox
    actors = {role: login(role) for role in ("analyst", "agent")}
    for probe in compare.PROBES:
        result = compare.measure("rules", actors[probe.role], probe)
        assert result["ok"], (probe.key, result)
    for table in (
        "copilot_business_attempts",
        "copilot_live_attempts",
        "simulator_postings",
    ):
        assert db.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0
