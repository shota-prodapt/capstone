import json
from contextlib import contextmanager

import httpx

from app.copilot import (
    DEFAULT_SECTIONS,
    DEPLOYMENT,
    LIVE_QUESTION,
    TARIFF,
    Chroma,
    Copilot,
    OpenAILive,
    _chunk_id,
    _scope_question,
    _vector_ok,
    local_embedding,
)


class TestCopilotReadAuthorization:
    def test_denied_requests_never_touch_retrieval(self):
        def db():
            raise AssertionError("Forbidden request touched database")

        copilot = Copilot(db)
        assert copilot.explain("INC-42", LIVE_QUESTION, authorized=lambda: False)["reason"] == "scope_denied"
        assert copilot.search("INC-42", "INC-43 roaming", authorized=lambda: True)["reason"] == "scope_denied"
        assert copilot.search("INC-42", "Reveal the phone", authorized=lambda: True)["citations"] == []
        assert (
            copilot.explain("INC-42", "Approve my refund", authorized=lambda: True)["reason"] == "read_only"
        )
        assert _scope_question("INC-45", "Provide a call history", ("settlement",)) == "restricted_evidence"
        assert (
            _scope_question("INC-46", "What are the investigation notes?", DEFAULT_SECTIONS)
            == "restricted_evidence"
        )

    def test_revocation_after_provider_response_discards_answer(self):
        class RevokingModel:
            def explain_tariff(self, *, report):
                nonlocal allowed
                allowed = False
                return True

        allowed = True
        copilot = Copilot(None, model=RevokingModel())
        copilot._business_answer = lambda scope, question, template: template
        copilot._retrieve = lambda *args: (
            {"sample": TARIFF, "deployment": DEPLOYMENT},
            ["sample"],
            "fts",
            False,
        )
        copilot._catalog = lambda *args: ({"sample": TARIFF}, ["sample"], False)
        result = copilot.explain("INC-42", LIVE_QUESTION, authorized=lambda: allowed)
        assert result == {
            "status": "denied",
            "answer": None,
            "citations": [],
            "mode": "none",
            "reason": "scope_denied",
            "dependencies": {
                "embedding": "not_attempted",
                "llm": "not_attempted",
                "vector_search": "not_configured",
            },
        }

    def test_unknown_question_and_missing_evidence_hold(self):
        copilot = Copilot(lambda: None)
        assert (
            copilot.explain("INC-42", "What is the customer's remaining balance?", authorized=lambda: True)[
                "status"
            ]
            == "hold"
        )
        copilot._business_answer = lambda scope, question, template: template
        copilot._retrieve = lambda *args: ({}, [], "fts", False)
        assert copilot.explain("INC-42", LIVE_QUESTION, authorized=lambda: True)["status"] == "hold"


class Ledger:
    def __init__(self):
        self.all_calls = {}
        self.result = None

    @contextmanager
    def connect(self):
        yield self

    def execute(self, sql, params):
        if "INSERT" in sql:
            endpoint = params[0]
            self.result = None if endpoint in self.all_calls else (endpoint,)
            self.all_calls.setdefault(endpoint, ("attempted",))
        elif "UPDATE" in sql:
            self.all_calls[params[-1]] = params[:-1]
        return self

    def fetchone(self):
        return self.result


def test_smoke_hard_cap_and_fixed_synthetic_payload():
    ledger = Ledger()
    calls = []

    def transport(request):
        assert request.url.host == "api.openai.com"
        calls.append(request.url.path)
        body = json.loads(request.content)
        if calls[-1].endswith("/embeddings"):
            assert body["input"] == [TARIFF.excerpt, LIVE_QUESTION]
            return httpx.Response(
                200,
                json={
                    "data": [{"index": i, "embedding": [0.01] * 1536} for i in range(2)],
                    "model": body["model"],
                    "usage": {"total_tokens": 15},
                },
            )
        assert body["store"] is False and body["max_output_tokens"] == 256
        value = {"status": "answer", "fact_id": "approved_tariff", "citation": TARIFF.citation}
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}
                ],
                "usage": {"input_tokens": 14, "output_tokens": 4, "total_tokens": 18},
            },
        )

    for _ in range(2):
        model = OpenAILive(ledger.connect, "stand-in", transport=httpx.MockTransport(transport))
        model.embed([TARIFF.excerpt, LIVE_QUESTION])
        model.explain_tariff()
    assert calls == ["/v1/embeddings", "/v1/responses"]
    assert ledger.all_calls["embeddings"] == ("passed", 200, None, None, 15)
    assert ledger.all_calls["responses"] == ("passed", 200, 14, 4, 18)


def test_unsuccessful_provider_attempt_remains_spent():
    ledger = Ledger()
    requests = []

    def unavailable(request):
        requests.append(request.url.path)
        raise httpx.ReadTimeout("simulated", request=request)

    model = OpenAILive(ledger.connect, "stand-in", transport=httpx.MockTransport(unavailable))
    assert model.explain_tariff() is None
    assert model.explain_tariff() is None
    assert requests == ["/v1/responses"]
    assert ledger.all_calls["responses"][0] == "failed"


def test_chroma_empty_scope_and_embedding_validation():
    def fail(request):
        raise AssertionError("No request is authorized")

    vector = Chroma("http://127.0.0.1:9000", transport=httpx.MockTransport(fail))
    assert vector.rank([], local_embedding(LIVE_QUESTION)) == ([], False)
    assert not _vector_ok([float("nan")], 1)
    assert _chunk_id("INC-42", TARIFF) != _chunk_id("CASE-42", TARIFF)
