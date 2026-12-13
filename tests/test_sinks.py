import json
import unittest

from tools.sinks import EXPECTED, markers, scan


class OfflineSinkChecks(unittest.TestCase):
    def setUp(self):
        self.seeds = markers()
        self.samples = [(p, {"trace": "corr-42", "status": "ok"}) for p in sorted(EXPECTED)]

    def test_expected_manifest(self):
        report = scan(self.samples, self.seeds)
        self.assertEqual(report["result"], "NO_MATCH")
        self.assertEqual(report["observations"], 20)

    def test_every_marker_at_every_point(self):
        for p in EXPECTED:
            for marker in self.seeds.values():
                rows = self.samples + [(p, {"nested": [{"value": marker}]})]
                report = scan(rows, self.seeds)
                self.assertEqual(report["result"], "DETECTED")
                self.assertEqual(report["hits"], 1)
                self.assertFalse(marker in json.dumps(report))

    def test_response_detected_before_display_and_retry(self):
        raw = self.seeds["msisdn"]
        report = scan(
            self.samples
            + [
                ("raw_response", (raw[:5] + "-" + raw[5:]).encode()),
                ("retry", json.dumps({self.seeds["name"]: "metadata"})),
            ],
            self.seeds,
        )
        self.assertEqual(report["hits"], 2)

    def test_missing_observation_blocks(self):
        for p in EXPECTED:
            rows = [x for x in self.samples if x[0] != p]
            self.assertEqual(scan(rows, self.seeds)["result"], "UNVERIFIED")

    def test_invalid_data_blocks(self):
        for bad in (None, b"\xff", {}, [], " ", "null", object()):
            self.assertEqual(scan(self.samples + [("otel", bad)], self.seeds)["result"], "UNVERIFIED")
        self.assertEqual(scan(self.samples, {})["result"], "UNVERIFIED")
        self.assertEqual(scan(self.samples + [("other", "ok")], self.seeds)["result"], "UNVERIFIED")
