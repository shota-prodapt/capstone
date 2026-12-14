"""Local harness checks. No provider calls, external services or formal load test."""

from pathlib import Path
from threading import Barrier

import httpx
import pytest

from tools.phase9_load import arguments, percentiles
from tools.phase9_load_environment import native_options, server_environment
from tools.phase9_load_mixed import copilot, import_and_run, server_timings, summary


def test_load_modes_require_separate_targets(tmp_path):
    mixed = ["--scenario", "mixed", "--admin-dsn-file", "private/native-v7/admin.dsn"]
    args = arguments([*mixed, "--workers", "50"])
    assert args.workers == 50 and args.requests == 100
    assert arguments(["--url", "http://127.0.0.1:8849", "--accounts", "private/demo.json"]).scenario == "read"
    for invalid in [
        [],
        [*mixed, "--url", "http://127.0.0.1:8849"],
        [*mixed, "--local"],
        [*mixed, "--steady-rate", "4", "--peak-rate", "4"],
        [*mixed, "--batches", "51"],
    ]:
        with pytest.raises(SystemExit):
            arguments(invalid)
    with pytest.raises(ValueError):
        native_options(tmp_path / "private" / "native-v6" / "admin.dsn")


def test_load_environment_authorizes_runtime_only(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-value")
    monkeypatch.setenv("P9_LIVE_BUSINESS", "1")
    monkeypatch.setenv("P9_VALIDATION", "1")
    env = server_environment("dbname=p9_load_test user=p9admin", Path("inbox"), "http://127.0.0.1:55993")
    assert "OPENAI_API_KEY" not in env and "p9admin" not in env["P9_DATABASE_URL"]
    assert env["P9_LIVE_BUSINESS"] == env["P9_LIVE_SMOKE"] == "0"
    assert env["P9_LOCAL_RAG"] == env["P9_TIMING"] == env["P9_VALIDATION"] == "1"


def test_load_rejects_unexpected_fallback_and_retains_timeout():
    class Replies:
        def send(self, route, body):
            if route == "/search":
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(
                200, json={"status": "answer", "mode": "template_fts", "citations": ["demo"]}
            )

    _, _, rows = copilot(Replies(), 0, 2, True, Barrier(1))
    result = summary(rows)
    assert result["error_count"] == 2
    assert result["outcomes"] == {"timeout": 1, "unexpected_result": 1}


def test_load_rejects_duplicates_and_incomplete_reconciliation():
    class Replies:
        def __init__(self, replay):
            self.replay = replay

        def send(self, route, body):
            if route == "/imports":
                return httpx.Response(
                    202, json={"id": "usage:test", "accepted_rows": 1, "replayed": self.replay}
                )
            return httpx.Response(202, json={"batch_id": "usage:test", "status": "held", "replayed": False})

    for replay in (True, False):
        _, rows = import_and_run(Replies(replay), {"hash": "test"}, 0)
        assert len(rows) == (1 if replay else 2)
        assert rows[-1].outcome == "unexpected_result"


def test_load_aggregate_only_timings():
    raw = "postgres;dur=18.0, bge;dur=0.25, llm;dur=NaN, personal;dur=100"
    assert server_timings(raw) == {"postgres": 18.0, "bge": 0.25}
    assert percentiles(range(1, 101)) == {"p50_ms": 50, "p95_ms": 95}
