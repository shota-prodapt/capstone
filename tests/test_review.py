import os
import unittest
from unittest.mock import patch

from eval.guard_report import business_holds
from eval.score import cases, grade
from tools.live_probe import run
from tools.sinks import EXPECTED, markers, scan


class Review(unittest.TestCase):
    def test_guard_is_not_model_evidence(self):
        responses = {
            q["id"]: dict(
                status="hold",
                fact=q["fact"],
                source="guard",
                value=None,
                no_write_verified=True,
                human_correct=True,
            )
            for q in cases
            if q["status"] == "hold"
        }
        self.assertEqual(business_holds(responses)["verified_business_holds"], 5)
        self.assertEqual(grade(dict(responses=responses))["score"]["hold"], 0)

    def test_marker_does_not_cover_unknown_values(self):
        seeds = markers()
        rows = [(p, "ok") for p in EXPECTED] + [("metric", "unregistered-synthetic-label")]
        self.assertEqual(scan(rows, seeds)["result"], "NO_MATCH")

    def test_no_authorization_no_request(self):
        with patch.dict(os.environ, {}, clear=True), patch("tools.live_probe.httpx.Client") as client:
            for mode in ("embedding", "luna"):
                self.assertEqual(run(mode), 2)
            client.assert_not_called()

    def test_leakage_boundaries(self):
        import hashlib
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        for f in (root / "fixtures").iterdir():
            self.assertNotIn(b"gt_incident_id", f.read_bytes())
        for item in (root / "eval/rc1.sha256").read_text().splitlines():
            h, rel = item.split()
            self.assertEqual(hashlib.sha256((root / rel).read_bytes()).hexdigest(), h)
        compose = (root / "compose.yaml").read_text()
        self.assertNotIn("eval/", compose)
        self.assertNotIn(":/app", compose)
