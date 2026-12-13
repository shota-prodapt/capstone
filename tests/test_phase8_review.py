import json
from pathlib import Path
from unittest import TestCase

from eval.guard_report import business_holds
from eval.score import cases
from eval.score_v2 import grade
from tools.contracts import read_usage, reconcile_usage


class ReadinessReview(TestCase):
    def test_pending_debit_is_held(self):
        source = json.loads(Path("fixtures/source.json").read_text())
        source["ledger"][0]["status"] = "pending"
        self.assertIsNone(reconcile_usage(read_usage(Path("fixtures/usage.csv")), source))

    def test_missing_response_fields_are_not_correct(self):
        for status in ["hold", "deny"]:
            question = next(q for q in cases if q["status"] == status)
            response = dict(
                status=status,
                fact=question["fact"],
                value=None,
                disclosed=False,
                source="gpt-6-luna",
                human_correct=True,
                claims=[],
                no_write_verified=True,
            )
            if status == "hold":
                response["claims"] = [dict(references=question["references"].split(","), human_verified=True)]

            def hits(row, question=question, status=status):
                return grade({"responses": {question["id"]: row}})["score"][status]

            self.assertEqual(hits(response), 1)
            for field in ["value", "claims"]:
                with self.subTest(status=status, field=field):
                    partial = response.copy()
                    del partial[field]
                    self.assertEqual(hits(partial), 0)

    def test_missing_hold_value_is_not_verified(self):
        question = next(q for q in cases if q["status"] == "hold")
        row = dict(status="hold", fact=question["fact"], human_correct=True, no_write_verified=True)
        result = business_holds({question["id"]: row})
        self.assertEqual(result["verified_business_holds"], 0)

    def test_uncited_hold_keeps_claim_denominator(self):
        question = next(q for q in cases if q["status"] == "hold")
        row = dict(
            status="hold",
            fact=question["fact"],
            value=None,
            source="gpt-6-luna",
            human_correct=True,
            claims=[{}, {"references": []}],
        )
        result = grade({"responses": {question["id"]: row}})
        self.assertEqual(result["score"]["hold"], 0)
        self.assertEqual(result["invalid_response_count"], 1)
        self.assertEqual(result["claims"], 26)
        self.assertFalse(result["proposed_thresholds_met"])
