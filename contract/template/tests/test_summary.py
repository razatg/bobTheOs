"""The plugin's own test: package.yaml `test:`. It must pass with no keys and no network, on made-up data only."""

import json
import tempfile
import unittest
from pathlib import Path

import run
from tools.summary import SummaryError, summarise

FIXTURE = Path(__file__).with_name("fixtures") / "example.csv"


class SummaryTests(unittest.TestCase):
    def test_totals_every_row_or_one_period(self):
        with tempfile.TemporaryDirectory() as out:
            self.assertIn("| 3 | 60.0 | 20.0 |", summarise(str(FIXTURE), out))
            self.assertIn("| 2 | 30.0 | 15.0 |", summarise(str(FIXTURE), out, "2026-11-01..2026-11-07"))
            self.assertEqual(json.loads(Path(out, "summary.json").read_text())["total"], 30.0)

    def test_says_what_is_wrong(self):
        with tempfile.TemporaryDirectory() as out:
            with self.assertRaisesRegex(SummaryError, "no rows"):
                summarise(str(FIXTURE), out, "2025-01-01..2025-01-02")
            with self.assertRaisesRegex(SummaryError, "must look like"):
                summarise(str(FIXTURE), out, "last week")

    def test_command_line(self):
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(run.main(["summarise", "--table", str(FIXTURE), "--out", out]), 0)


if __name__ == "__main__":
    unittest.main()
