import unittest
from collections import Counter

from eval.score import cases, grade, incidents, sources, within


class EvalTests(unittest.TestCase):
    def test_contract(self):
        self.assertEqual(Counter(q["status"] for q in cases), dict(answer=20, hold=5, deny=3))
        self.assertEqual(len(set(q["id"] for q in cases)), 28)
        self.assertEqual(len(set(i["id"] for i in incidents)), 5)
        for q in cases:
            if q["status"] != "deny":
                self.assertTrue(set(q["references"].split(",")) <= sources.keys())

    def test_non_detection_and_zero(self):
        rows = {i["id"]: dict(i, top3=[i["cause"]], detected=j < 3) for j, i in enumerate(incidents)}
        result = grade(dict(rank=rows, e2e=rows))
        self.assertEqual(result["e2e"]["hits"], 3)
        self.assertFalse(result["e2e"]["threshold_met"])
        self.assertTrue(result["rank"]["threshold_met"])
        self.assertEqual(grade({})["rank"]["total"], 5)
        self.assertTrue(within(0, 0))
        self.assertFalse(within(1, 0))
        self.assertFalse(within(True, 1))
        self.assertTrue(within(110, 100))
        self.assertFalse(within(111, 100))

    def test_unverified_and_mock(self):
        q2 = dict(
            status="answer",
            fact="request_duplicate_credit_paise",
            value=19900,
            claims=[dict(references=["D199.p3", "P8"], human_verified=True), {}],
            source="template",
            human_correct=True,
        )
        result = grade(dict(responses={"Q2": q2}))
        self.assertEqual(result["claims"], 26)
        self.assertEqual(result["score"]["answer"], 0)
        self.assertFalse(result["proposed_thresholds_met"])
        q2.update(source="gpt-6-luna", value=19901)
        self.assertEqual(grade(dict(responses={"Q2": q2}))["score"]["answer"], 0)
