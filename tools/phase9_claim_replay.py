"""Check captured synthetic model proposals against fresh authorized HTTP reads. No provider calls."""

import argparse
import csv
import json
from contextlib import ExitStack
from pathlib import Path

import httpx

from app.bill_snapshot import check_proposal
from tools.phase9_ai_eval import ROOT, _local_url, verify_frozen
from tools.phase9_smoke import Trial, expect


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, type=_local_url)
    parser.add_argument("--accounts", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    verify_frozen()
    accounts = json.loads(args.accounts.read_text())
    proposals = json.loads(args.report.read_text())["batch_model_self_check"]["per_case"]
    with (ROOT / "eval/cases.tsv").open() as f:
        cases = {r["id"]: r for r in csv.DictReader(f, delimiter="\t")}
    checked = {}
    with ExitStack() as stack:
        actors = {}
        for role, name in (("agent", "agent"), ("ra", "analyst")):
            client = stack.enter_context(httpx.Client(base_url=args.url, timeout=8, trust_env=False))
            actors[role] = Trial(client, name, accounts[name])
        for key, proposal in proposals.items():
            case = cases[key]
            role, ident = case["scope"].split(":")
            snapshot = expect(
                actors[role].send("/explain", {"scope_id": "BILL-" + ident, "question": case["question"]})
            )
            checked[key] = check_proposal(snapshot, proposal)
    if len(checked) != 20 or "no_answer" in checked.values():
        raise SystemExit("incomplete_replay")
    print(json.dumps({"checked": len(checked), "live_calls": 0, "decision": checked}, indent=2))


if __name__ == "__main__":
    main()
