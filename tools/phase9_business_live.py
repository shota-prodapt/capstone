"""Capture two ordinary app explanations in a dedicated, explicitly live-enabled demo."""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path

import httpx

from app.business_grounding import Q2, Q2_SCOPE, Q3, Q3_SCOPE
from tools.phase9_ai_eval import _local_url
from tools.phase9_smoke import Trial


def capture(url, accounts):
    results = {}
    with ExitStack() as stack:

        def session(name):
            client = stack.enter_context(
                httpx.Client(base_url=url, timeout=16, trust_env=False, follow_redirects=False)
            )
            return Trial(client, name, accounts[name])

        actors = {name: session(name) for name in ("agent", "analyst", "operator")}
        before = actors["operator"].get("/ops")["metrics"]
        for scenario, role, scope, question in (
            ("Q2", "agent", Q2_SCOPE, Q2),
            ("Q3", "analyst", Q3_SCOPE, Q3),
        ):
            try:
                reply = actors[role].send("/explain", {"scope_id": scope, "question": question})
                body = reply.json()
                results[scenario] = {
                    "http": reply.status_code,
                    "status": body.get("status"),
                    "mode": body.get("mode"),
                    "llm_verification": body.get("llm_verification"),
                    "llm_health": body.get("dependencies", {}).get("llm"),
                    "references": [row["id"] for row in body.get("citations", [])],
                    "correlation": reply.headers.get("X-Correlation-ID"),
                }
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                # A disconnected client must never trigger a second app or provider attempt.
                results[scenario] = {"status": "local_reply_unavailable", "retries": 0}
        after = actors["operator"].get("/ops")["metrics"]
    new_attempts = after["ai_requests"] - before["ai_requests"]
    expected_refs = {"Q2": {"D199.p3", "P8"}, "Q3": {"C07.change", "R200.p2", "T011"}}
    verified = all(
        result.get("http") == 200
        and result.get("status") == "answer"
        and result.get("mode") == "luna_grounded"
        and result.get("llm_verification") == "verified"
        and set(result["references"]) == expected_refs[case]
        for case, result in results.items()
    )
    return {
        "cases": results,
        "new_application_attempts": new_attempts,
        "additional_tokens": after["ai_tokens"] - before["ai_tokens"],
        "request_cap": 2,
        "valid": bool(verified and new_attempts == 2),
        "independent_evaluation": "pending",
        "transport_retries": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, type=_local_url)
    parser.add_argument("--accounts", type=Path, default=Path("private/accounts.json"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("report path already exists")
    try:
        with args.output.open("x", encoding="utf-8") as handle:
            try:
                result = capture(args.url, json.loads(args.accounts.read_text()))
            except (OSError, ValueError, KeyError, AssertionError, httpx.HTTPError) as exc:
                result = {
                    "valid": False,
                    "status": "app_probe_failed",
                    "failure_type": type(exc).__name__,
                    "transport_retries": 0,
                }
            formatted = json.dumps(result, indent=2) + "\n"
            handle.write(formatted)
        print(formatted, end="")
        return 0 if result["valid"] else 1
    except OSError:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
