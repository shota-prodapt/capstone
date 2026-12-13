import json
from contextlib import contextmanager

import httpx
import pytest

from app.copilot import (
    LIVE_QUESTION,
    TARIFF,
    Chroma,
    Copilot,
    OpenAILive,
    _chunk_id,
    local_embedding,
)
from app.privacy import PrivacyBoundary, PrivacyViolation
from tools.sinks import EXPECTED, markers


def test_all_phase8_marker_types_fail_closed_at_each_named_gate():
    seeds = markers()
    observer = PrivacyBoundary(canaries=tuple(seeds.values()))
    for point in EXPECTED:
        observer.observe(point, {"code": "ok"})
        for canary in seeds.values():
            with pytest.raises(PrivacyViolation, match="^privacy_boundary_blocked$"):
                observer.observe(point, {"data": [canary]})
    readings = observer.snapshot()
    assert readings["observed"] == dict.fromkeys(EXPECTED, 12)
    assert readings["blocked"] == dict.fromkeys(EXPECTED, 11)
    assert all(value not in json.dumps(readings) for value in seeds.values())


def test_invalid_or_unreadable_payloads_fail_closed():
    boundary = PrivacyBoundary()
    invalid = (
        b"\xff",
        object(),
        {"nested": [float("nan")]},
        0,
        {"unexpected": "value"},
        {"ok": "team@example.invalid"},
    )
    for payload in invalid:
        with pytest.raises(PrivacyViolation):
            boundary.observe("error", payload, allowed_fields=("ok",))
    assert boundary.snapshot()["blocked"] == {"error": len(invalid)}


class Attempts:
    def __init__(self):
        self.claimed = {}
        self.row = None

    @contextmanager
    def connect(self):
        yield self

    def execute(self, sql, params):
        if "INSERT" in sql:
            endpoint = params[0]
            self.row = None if endpoint in self.claimed else (endpoint,)
            self.claimed.setdefault(endpoint, ("attempted",))
        elif "UPDATE" in sql:
            self.claimed[params[-1]] = params[:-1]
        return self

    def fetchone(self):
        return self.row


def _provider_body(payload, outcome):
    return {
        "model": payload["model"],
        "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(outcome)}]}],
        "usage": {"total_tokens": 24},
    }


def test_actual_mock_post_and_decoded_provider_body_are_checked():
    marker = "restrictedfixture_text987304"
    ledger = Attempts()
    sent = []
    outcome = {"status": "answer", "fact_id": "approved_tariff", "citation": "R200.p2"}
    boundary = PrivacyBoundary(canaries=(marker,))

    def provider(request):
        sent.append(json.loads(request.content))
        assert request.url.host == "api.openai.com"
        payload = sent[-1]
        assert payload["input"][0]["role"] == "developer"
        assert not any(marker in row["content"] for row in payload["input"])
        return httpx.Response(200, json=_provider_body(payload, outcome))

    model = OpenAILive(
        ledger.connect, "synthetic-only", transport=httpx.MockTransport(provider), boundary=boundary
    )
    statuses = []
    assert model.explain_tariff(report=statuses.append)
    assert len(sent) == 1
    assert statuses == ["healthy"]
    assert boundary.snapshot() == {
        "observed": {"tool_result": 1, "final_prompt": 1, "raw_response": 1},
        "blocked": {},
    }


def test_raw_provider_block_sets_status_and_consumes_attempt_without_echo():
    marker = "restrictedfixture_text987306"
    ledger = Attempts()
    seen = 0
    boundary = PrivacyBoundary(canaries=(marker,))

    def provider(request):
        nonlocal seen
        seen += 1
        value = {"status": "answer", "fact_id": marker, "citation": "R200.p2"}
        body = _provider_body(json.loads(request.content), value)
        # Verify inspection of the structured content inside the decoded response.
        body["output"][0]["content"][0]["text"] = json.dumps(value).replace("_", "\\u005f")
        return httpx.Response(200, json=body)

    model = OpenAILive(
        ledger.connect, "synthetic-only", transport=httpx.MockTransport(provider), boundary=boundary
    )
    statuses = []
    assert model.explain_tariff(report=statuses.append) is None
    assert model.explain_tariff(report=statuses.append) is None
    assert seen == 1
    assert statuses == ["blocked", "budget_exhausted"]
    assert ledger.claimed["responses"] == ("blocked", 200, None, None, None)
    assert boundary.snapshot()["blocked"]["raw_response"] == 1


@pytest.mark.parametrize("index,point", [(0, "embed_chunk"), (1, "embed_query")])
def test_pre_transport_embedding_block_does_not_spend_allowance(index, point):
    marker = "fixtureoutbound_84937"
    ledger = Attempts()
    boundary = PrivacyBoundary(canaries=(marker,))
    texts = [TARIFF.excerpt, LIVE_QUESTION]
    texts[index] += " " + marker

    def never_send(request):
        raise AssertionError("blocked content reached provider transport")

    model = OpenAILive(
        ledger.connect, "test-only", transport=httpx.MockTransport(never_send), boundary=boundary
    )
    statuses = []
    assert model.embed(texts, report=statuses.append) is None
    assert statuses == ["blocked"] and ledger.claimed == {}
    assert boundary.snapshot()["blocked"] == {point: 1}


def test_mock_vector_readback_rejects_unexpected_document():
    marker = "fixturevector_08347"
    boundary = PrivacyBoundary(canaries=(marker,))
    ident = _chunk_id("INC-42", TARIFF)
    version = TARIFF.version
    vector = local_embedding(TARIFF.excerpt)
    wire = []

    def chroma(request):
        wire.append(request.url.path)
        if request.url.path.endswith("/collections"):
            return httpx.Response(
                200, json={"id": "af8ac50b-e00b-441c-b193-2bd423ba76d0", "metadata": {"hnsw:space": "cosine"}}
            )
        if request.url.path.endswith("/upsert"):
            assert set(json.loads(request.content)) == {"ids", "metadatas", "embeddings"}
            return httpx.Response(201, json={})
        if request.url.path.endswith("/get"):
            return httpx.Response(
                200,
                json={
                    "ids": [ident],
                    "embeddings": [vector],
                    "metadatas": [{"version": version}],
                    "documents": [marker],
                },
            )
        raise AssertionError("readback violation allowed query")

    adapter = Chroma("http://127.0.0.1:1234", transport=httpx.MockTransport(chroma), boundary=boundary)
    with pytest.raises(PrivacyViolation):
        adapter.rank([(ident, version, vector)], vector)
    assert len(wire) == 3
    assert boundary.snapshot() == {
        "observed": {"reindex": 1, "vector_write": 1, "vector_read": 1},
        "blocked": {"vector_read": 1},
    }


def test_chroma_zero_candidates_is_healthy_and_final_output_violation_holds():
    class EmptyVector:
        def rank(self, entries, query):
            return [], False

    class TestCatalog(Copilot):
        def _catalog(self, *_):
            return {"approved": TARIFF}, ["approved"], False

    result = TestCatalog(None, EmptyVector()).search("INC-42", "Roaming tariff", authorized=lambda: True)
    assert result["mode"] == "fts" and result["dependencies"]["vector_search"] == "healthy"
    boundary = PrivacyBoundary(canaries=("approved sample roaming",))
    result = TestCatalog(None, boundary=boundary).search("INC-42", "Roaming tariff", authorized=lambda: True)
    assert result["status"] == "hold" and not result["citations"]
    assert result["dependencies"]["sensitive_data"] == "unavailable"


def test_mock_embedding_response_selected_only_once_and_inspected():
    boundary = PrivacyBoundary()
    ledger = Attempts()
    sent = []

    def provider(request):
        assert request.url.path.endswith("/embeddings")
        payload = json.loads(request.content)
        sent.append(payload["input"])
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "data": [{"index": i, "embedding": [0.5] * 1536} for i in range(len(payload["input"]))],
                "usage": {"total_tokens": 11},
            },
        )

    model = OpenAILive(
        ledger.connect, "synthetic-only", transport=httpx.MockTransport(provider), boundary=boundary
    )
    statuses = []
    assert len(model.embed([TARIFF.excerpt, LIVE_QUESTION], report=statuses.append)) == 2
    assert model.embed([TARIFF.excerpt, LIVE_QUESTION], report=statuses.append) is None
    assert statuses == ["healthy", "budget_exhausted"]
    assert sent == [[TARIFF.excerpt, LIVE_QUESTION]]
    assert boundary.snapshot() == {
        "observed": {"embed_chunk": 2, "embed_query": 2, "embed_response": 1},
        "blocked": {},
    }
