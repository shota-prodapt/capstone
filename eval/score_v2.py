"""Validate response fields before delegating to the frozen 8.0-rc1 scorer."""
import json
import sys
from pathlib import Path

from eval import score


def valid_response(row):
    if not isinstance(row, dict) or "value" not in row:
        return False
    claims = row.get("claims")
    if not isinstance(claims, list):
        return False
    if row.get("status") == "deny":
        return claims == []
    if not claims:
        return False
    for claim in claims:
        if not isinstance(claim, dict):
            return False
        references = claim.get("references", [])
        if not isinstance(references, list) or not references:
            return False
        if not all(isinstance(ref, str) and ref.strip() for ref in references):
            return False
    return True


def grade(run):
    responses = run.get("responses", {})
    accepted = {}
    invalid_count = 0
    for key, row in responses.items():
        if valid_response(row):
            accepted[key] = row
            continue
        invalid_count += 1
        # Keep every uncited claim in the denominator and withhold credit.
        claims = row.get("claims") if isinstance(row, dict) else None
        count = len(claims) if isinstance(claims, list) else 1
        accepted[key] = {"claims": [{}] * max(1, count)}
    # Missing rows still count against the fixed denominators in score.grade.
    result = score.grade(dict(run, responses=accepted))
    result["invalid_response_count"] = invalid_count
    if result["invalid_response_count"]:
        result["proposed_thresholds_met"] = False
    return result


if __name__ == "__main__":
    payload = json.loads(Path(sys.argv[1]).read_text()) if len(sys.argv) > 1 else {}
    print(json.dumps(grade(payload), indent=2))
