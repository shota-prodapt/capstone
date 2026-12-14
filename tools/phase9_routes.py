"""Synthetic retrieval and failure checks on a fresh validation database."""

import json
import os
import socket
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app import rag
from app.business_grounding import Q2, Q2_SCOPE, Q3, Q3_SCOPE
from app.cloud_verifier import OpenAILive
from app.main import create_app
from tools.phase9_evidence import capture
from tools.phase9_lab import CHROMA, RUNTIME, environment
from tools.phase9_smoke import Trial, expect

QUERIES = (
    ("agent", Q2_SCOPE, "My balance was deducted two times.", "P8"),
    ("analyst", Q3_SCOPE, "Which roaming plan was rolled out last week?", "C07.change"),
    ("analyst", Q3_SCOPE, "Where is the authorized rate?", "R200.p2"),
    ("analyst", Q3_SCOPE, "Overseas plan price approved for travel", "R200.p2"),
    ("agent", Q2_SCOPE, "What checks are required before a refund?", "D199.p3"),
    ("analyst", Q3_SCOPE, "What amount was actually debited?", "T011"),
    ("analyst", Q3_SCOPE, "What changed in the deployment?", "C07.change"),
    ("agent", Q2_SCOPE, "My account lost money twice", "P8"),
)


def retrieval(accounts):
    result = {}
    for mode, url in (("fts", ""), ("hybrid", CHROMA)):
        with patch.dict(os.environ, P9_CHROMA_URL=url):
            app = create_app()
            rows = []
            for role, scope, query, expected in QUERIES:
                with TestClient(app) as client:
                    actor = Trial(client, role, accounts[role])
                    reply = expect(actor.send("/search", {"scope_id": scope, "query": query}))
                    refs = [doc["id"] for doc in reply["citations"]]
                    rows.append(dict(expected=expected, refs=refs, mode=reply["mode"]))
            result[mode] = {
                "top1": sum(row["refs"][:1] == [row["expected"]] for row in rows),
                "top3": sum(row["expected"] in row["refs"][:3] for row in rows),
                "cases": rows,
            }
    return result


def cascade(accounts):
    app = create_app()
    hits = 0

    def timeout(request):
        nonlocal hits
        hits += 1
        raise httpx.ReadTimeout("simulated cloud timeout", request=request)

    cp = app.state.copilot
    cp.business_model = OpenAILive(
        app.state.connect, "mock-only", transport=httpx.MockTransport(timeout), boundary=cp.boundary
    )
    steps = []
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{unused.getsockname()[1]}/v1/chat/completions"
        for role, scope, question, url in (
            ("agent", Q2_SCOPE, Q2, rag.CHAT_URL),
            ("analyst", Q3_SCOPE, Q3, closed),
            ("analyst", Q3_SCOPE, Q3, rag.CHAT_URL),
        ):
            with patch.object(rag, "CHAT_URL", url), TestClient(app) as client:
                actor = Trial(client, role, accounts[role])
                reply = expect(actor.send("/explain", {"scope_id": scope, "question": question}))
                steps.append(
                    dict(
                        mode=reply["mode"],
                        route=reply["rag"],
                        citations=sorted(d["id"] for d in reply["citations"]),
                    )
                )
    return {
        "provider": "simulated cloud timeout, real local services and closed chat port",
        "simulated_requests": hits,
        "steps": steps,
    }


def run(folder, report):
    accounts = json.loads((folder / RUNTIME / "accounts.json").read_text())
    with patch.dict(
        os.environ,
        environment(),
        clear=True,
        P9_DATABASE_URL_FILE=str(folder / RUNTIME / "runtime.dsn"),
        P9_LOCAL_RAG="1",
        P9_CHROMA_URL=CHROMA,
    ):
        for name, probe in (("retrieval", retrieval), ("cascade", cascade)):
            with (report / (name + ".json")).open("x") as out:
                json.dump(probe(accounts), out, indent=2)
            capture(report, name + ".json")
