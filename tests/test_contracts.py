"""Independent fixture acceptance checks. No live ledger or API."""

import json
import unittest
from pathlib import Path

from pypdf import PdfReader

from tools.contracts import check_proposal, dedup, read_usage, reconcile_usage

F = Path(__file__).resolve().parents[1] / "fixtures"


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.source = json.loads((F / "source.json").read_text())
        self.row = read_usage(F / "usage.csv")

    def test_sources(self):
        doc = PdfReader(str(F / "tariff.pdf"))
        self.assertIn("R200 v3 | Roaming day pass | INR 200.00", doc.pages[1].extract_text())
        (item,) = json.loads((F / "recharge.json").read_text())
        self.assertEqual(item["balance_before_paise"] + item["amount_paise"], item["balance_after_paise"])
        self.assertIn("T011 FORWARDED corr-42", (F / "mediation.log").read_text())
        self.assertEqual(self.source["deployment"]["version"], "v4")
        self.assertEqual(self.row["correlation_id"], "corr-42")

    def test_replay(self):
        fw = read_usage(F / "usage.fw")
        self.assertEqual(dedup([self.row, fw], "record_id"), [self.row])
        with self.assertRaises(ValueError):
            dedup([self.row, dict(fw, rated_amount_paise=24000)], "record_id")
        posting = self.source["ledger"][0]
        self.source["ledger"].extend([posting, dict(posting, posting_id="L012")])
        self.assertEqual(reconcile_usage(self.row, self.source), 30000)

    def test_first_case_and_denial(self):
        delta = reconcile_usage(self.row, self.source)
        self.assertEqual(delta, 5000)
        before = list(self.source["ledger"])
        with self.assertRaises(PermissionError):
            self.source["ledger"].append(check_proposal(delta, 5000, False))
        self.assertEqual(self.source["ledger"], before)
        self.assertEqual(check_proposal(delta, 5000, True), 5000)

    def test_missing_and_overlap(self):
        for approved in ([], self.source["approved"] * 2):
            diff = reconcile_usage(self.row, dict(self.source, approved=approved))
            self.assertIsNone(diff)
            with self.assertRaises(PermissionError):
                check_proposal(diff, 5000, True)

    def test_negative_is_not_zero(self):
        self.source["ledger"].append(dict(tx="T011", posting_id="L2", paise=6000, kind="credit"))
        delta = reconcile_usage(self.row, self.source)
        self.assertEqual(delta, -1000)
        with self.assertRaises(PermissionError):
            check_proposal(delta, 1000, True)

    def test_fixture_population_and_late_credit(self):
        data = json.loads((F / "cohort.json").read_text())
        affected = [r for r in data["rows"] if r["debit"] > 20000]
        self.assertEqual({r["subject"] for r in affected}, {"S%03d" % i for i in range(1, 101)})
        self.assertEqual(sum(r["alarms"] for r in affected), 120)
        self.assertEqual([r["subject"] for r in affected if not r["alarms"]], ["S100"])
        pending = {r["tx"]: r["debit"] - 20000 - r["prior_credit"] for r in affected if not r["prior_credit"]}
        self.assertEqual((len(pending), sum(pending.values())), (90, 450000))
        late = data["late_credit"]
        pending[late["tx"]] -= late["paise"]
        self.assertEqual((pending["T011"], sum(pending.values())), (3000, 448000))

    def test_negative_control(self):
        # An assertion comparing incidence count alone would miss this substitution.
        truth = {"S%03d" % i for i in range(1, 101)}
        wrong = (truth - {"S100"}) | {"S101"}
        self.assertEqual(len(truth), len(wrong))
        self.assertNotEqual(truth, wrong)
        self.assertNotEqual(reconcile_usage(self.row, self.source), 0)

    def test_reject_boolean_float_and_non_integer_money(self):
        for bad in (True, False, 5000.0, "5000", None, -1, 2**63):
            with self.subTest(value=bad):
                for delta, amount in [(5000, bad), (bad, 1)]:
                    with self.assertRaises(PermissionError):
                        check_proposal(delta, amount, True)
                for field in ("approved", "ledger", "deployment"):
                    entry = self.source[field]
                    changed = (
                        [dict(entry[0], paise=bad)] if isinstance(entry, list) else dict(entry, paise=bad)
                    )
                    with self.assertRaises(ValueError):
                        reconcile_usage(self.row, {**self.source, field: changed})
        with self.assertRaises(ValueError):
            reconcile_usage(dict(self.row, duration_or_volume=True), self.source)
        with self.assertRaises(ValueError):
            reconcile_usage(dict(self.row, rated_amount_paise=False), self.source)

    def test_freeze_missing_debit_and_preserve_ledger_independence(self):
        credits_only = [dict(posting_id="c", kind="credit", paise=5000, tx="T011")]
        self.assertIsNone(reconcile_usage(self.row, dict(self.source, ledger=credits_only)))
        source = self.source
        source["deployment"]["paise"] = 40000
        self.assertEqual(reconcile_usage(dict(self.row, rated_amount_paise=30000), source), 5000)

    def test_approval_interval_end_excluded(self):
        self.source["approved"][0]["end"] = "2026-12-10T00:31:00Z"
        self.assertIsNone(reconcile_usage(self.row, self.source))
