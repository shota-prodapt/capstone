"""Score local deterministic incident predictions outside of application code."""

import json
import os
from pathlib import Path

from app.data import run_source, seed


def test_local_incident_thresholds(pg):
    seed(pg)
    result = run_source(pg, "seed:usage")
    truth = json.loads(Path("eval/incidents.json").read_text())
    measured = {r["incident_id"]: r for r in result["incidents"]}
    assert set(measured) == {case["id"] for case in truth} and len(measured) == 5
    hits = 0
    errors = []
    for case in truth:
        r = measured[case["id"]]
        assert r["unverified"] == 0
        hits += case["cause"] in [c["cause"] for c in r["root_causes"][:3]]
        for value, key in (
            (r["overcharged_subscribers"] + r["leakage_subscribers"], "count"),
            (r["overcharge_paise"] + r["leakage_paise"], "amount_paise"),
        ):
            expected = case[key]
            assert abs(value - expected) * 100 <= expected * 10
            errors.append(abs(value - expected) * 100 / max(1, expected))
    alarms = min(r["alarm_count"] for r in measured.values())
    assert hits * 100 >= len(truth) * 70 and alarms >= 100
    if destination := os.environ.get("P9_THRESHOLD_REPORT"):
        Path(destination).write_text(
            json.dumps(
                {
                    "cases": len(truth),
                    "top3_hits": hits,
                    "worst_error_pct": max(errors),
                    "min_alarms": alarms,
                    "scope": "known synthetic incidents",
                }
            )
        )
