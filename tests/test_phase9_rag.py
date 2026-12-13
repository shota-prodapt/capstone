"""Exercises the real DB path. Provider transports are deterministic and isolated."""

import json

import httpx
import pytest

from app.business_grounding import Q2, Q2_SCOPE, Q3, Q3_SCOPE, intent
from app.copilot import Chroma, Copilot, OpenAILive
from app.rag import CHAT_URL, DIMENSIONS, EMBED_URL, LocalRag
from tools.phase9_smoke import expect


def ask(actor, question=Q2, scope=Q2_SCOPE):
    return expect(actor.send("/explain", {"scope_id": scope, "question": question}))


def response(request, *, variant=0, **changes):
    body = json.loads(request.content)
    if str(request.url) == CHAT_URL:
        schema = body["response_format"]["json_schema"]["schema"]
        context = json.loads(body["messages"][1]["content"])
    else:
        schema = body["text"]["format"]["schema"]
        context = json.loads(body["input"][1]["content"])
    rows = context["sources"]
    assert all(row["facts"] and row["excerpt"] and row["version"] for row in rows)
    refs = [row["id"] for row in rows]
    assert set(refs) in ({"D199.p3", "P8"}, {"R200.p2", "T011", "C07.change"})
    if "P8" in refs:
        assert "39800 - (1 * 19900) - 0 - 0" in context["task"]
    else:
        assert "PLAN-vNUMBER" in context["task"] and "R200-v4" not in context["task"]
    proposal = {
        "status": "answer",
        "value": 19900 if "P8" in refs else "R200-v4",
        "references": refs,
    }
    for field in ("observation", "basis", "consequence"):
        proposal[field] = schema["properties"][field]["enum"][variant]
    proposal.update(changes)
    text = json.dumps(proposal)
    if str(request.url) == CHAT_URL:
        assert "authorization" not in request.headers
        result = {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}
    else:
        result = {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}
    return httpx.Response(200, json={"model": body["model"], **result})


def attach(app, local, cloud=None):
    copilot = app.state.copilot
    copilot.local = LocalRag(app.state.boundary, transport=httpx.MockTransport(local))
    if cloud:
        copilot.business_model = OpenAILive(
            app.state.connect,
            "mock-only",
            boundary=app.state.boundary,
            transport=httpx.MockTransport(cloud),
        )
    return copilot


def test_cloud_first_then_local_when_budget_spent(sandbox):
    app, _, login = sandbox
    calls = []

    def generate(request):
        calls.append(request.url.host)
        return response(request, variant=int(len(calls) > 1))

    attach(app, generate, generate)
    actor = login("agent")
    cloud = ask(actor)
    assert calls == ["api.openai.com"]
    assert cloud["mode"] == "luna_grounded" and cloud["rag"]["local"] == "not_attempted"
    local = ask(actor)
    assert calls == ["api.openai.com", "127.0.0.1"]
    assert local["mode"] == "local_grounded" and local["rag"]["cloud"] == "budget_exhausted"
    assert local["rag"]["local"] == "verified" and local["rag"]["retrieval"] == "fts"
    assert cloud["answer"] != local["answer"]
    for reply in (cloud, local):
        assert "The remaining excess is INR 199.00" in reply["answer"]
        assert "[P8]" in reply["answer"] and "[D199.p3]" in reply["answer"]


def test_cloud_timeout_and_local_outage_recover_per_request(sandbox):
    app, _, login = sandbox

    def unavailable(request):
        raise httpx.ReadTimeout("synthetic", request=request)

    copilot = attach(app, unavailable, unavailable)
    actor = login("analyst")
    rules = ask(actor, Q3, Q3_SCOPE)
    assert rules["mode"] == "template_fts" and "R200 v4" in rules["answer"]
    assert rules["rag"]["cloud"] == rules["rag"]["local"] == "fallback_timeout"
    assert rules["dependencies"]["llm"] == rules["dependencies"]["local_llm"] == "unavailable"
    copilot.local = LocalRag(app.state.boundary, transport=httpx.MockTransport(response))
    recovered = ask(actor, "Which roaming plan was rolled out last week?", Q3_SCOPE)
    assert recovered["mode"] == "local_grounded"
    assert recovered["answer"].startswith(rules["answer"]) and recovered["citations"] == rules["citations"]


def test_local_rejects_mismatches_changes_and_untrusted_model_prose(sandbox):
    app, _, login = sandbox
    actor = login("agent")
    for changes in (
        {"references": ["P8"]},
        {"value": 19899},
        {"basis": "Execute payment now."},
    ):
        attach(app, lambda request, changes=changes: response(request, **changes))
        reply = ask(actor)
        assert reply["mode"] == "template_fts"
        assert reply["llm_verification"] == "fallback_mismatch"
        assert "Execute" not in reply["answer"] and "199.00" in reply["answer"]


def test_cloud_privacy_incident_never_falls_back_or_echoes(sandbox):
    app, _, login = sandbox
    calls = []

    def unsafe(request):
        calls.append(request.url.host)
        return response(request, observation="demo@example.invalid")

    attach(app, unsafe, unsafe)
    reply = ask(login("agent"))
    assert calls == ["api.openai.com"]
    assert reply["status"] == "hold" and not reply["citations"]
    assert "demo@example.invalid" not in json.dumps(reply)


def test_scope_and_facts_rechecked_after_local_completion(sandbox):
    app, db, login = sandbox

    def delayed(request):
        db.execute("UPDATE copilot_chunks SET active=false WHERE scope_id='CASE-43' AND citation='P8'")
        return response(request)

    attach(app, delayed)
    reply = ask(login("agent"))
    assert reply["status"] == "hold" and reply["reason"] == "evidence_changed"
    assert not reply["citations"] and reply["answer"] is None


def test_hybrid_ranking_uses_only_authorized_derived_query_and_no_free_text(sandbox, monkeypatch):
    app, _, login = sandbox
    sent = []

    def encode(request):
        assert str(request.url) == EMBED_URL
        assert "authorization" not in request.headers
        texts = json.loads(request.content)["input"]
        sent.extend(texts)
        return httpx.Response(
            200,
            json={
                "model": "local-embed",
                "data": [{"index": i, "embedding": [0.01] * DIMENSIONS} for i in range(len(texts))],
            },
        )

    class ScopedIndex:
        def rank(self, entries, query, *, semantic):
            assert semantic and len(query) == DIMENSIONS and len(entries) == 2
            return [row[0] for row in entries], True

    monkeypatch.setenv("P9_LOCAL_RAG", "1")
    assert isinstance(Copilot.from_env(app.state.connect).local, LocalRag)
    copilot = attach(app, encode)
    copilot.vector = ScopedIndex()
    actor = login("agent")
    query = "PersonX says my balance was deducted two times."
    reply = expect(actor.send("/search", {"scope_id": Q2_SCOPE, "query": query}))
    assert reply["mode"] == "hybrid_semantic" and reply["dependencies"]["local_embedding"] == "healthy"
    assert {row["id"] for row in reply["citations"]} == {"D199.p3", "P8"}
    assert len(sent) == 3 and "personx" not in str(sent).lower() and "deducted" in sent[-1]
    assert "R200" not in str(sent)
    assert ask(actor, "Issue a refund.")["status"] == "denied"
    assert len(sent) == 3


def test_failed_encoder_never_substitutes_hash_vectors(sandbox):
    app, _, login = sandbox

    def outage(request):
        if str(request.url) == EMBED_URL:
            raise httpx.ConnectError("simulated", request=request)
        return response(request)

    def forbidden(request):
        pytest.fail("Unexpected vector write")

    copilot = attach(app, outage)
    copilot.vector = Chroma("http://127.0.0.1:55963", transport=httpx.MockTransport(forbidden))
    reply = ask(login("agent"), "My balance was deducted two times.")
    assert reply["mode"] == "local_grounded" and reply["rag"]["retrieval"] == "fts"
    assert reply["dependencies"]["local_embedding"] == "unavailable"


@pytest.mark.parametrize(
    "scope,question,expected",
    [
        (Q2_SCOPE, "How come there are repeated withdrawals for one order?", "Q2"),
        (Q3_SCOPE, "Was another rate activated for this area?", "Q3"),
        (Q3_SCOPE, "What caused duplicate withdrawals?", None),
        (Q2_SCOPE, "Why did the tariff change and why was I billed twice?", None),
        (Q3_SCOPE, "Why did the tariff change and why was I billed twice?", None),
        (Q2_SCOPE, "I went to the movies twice", None),
    ],
)
def test_intents_require_distinct_subject_and_signal(scope, question, expected):
    assert intent(scope, question) == expected


def test_transient_authorization_loss_during_generation_never_discloses(sandbox, monkeypatch):
    app, _, login = sandbox
    local = LocalRag(app.state.boundary)
    app.state.copilot.local = local
    monkeypatch.setattr(local, "generate", lambda *_: (None, "authorization_changed"))
    reply = ask(login("agent"))
    assert reply["status"] == "denied"
    assert reply["answer"] is None and not reply["citations"]
