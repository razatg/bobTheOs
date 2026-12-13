"""e2e-ads' own check: no keys, no network."""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run  # noqa: E402


class RunTests(unittest.TestCase):
    def test_the_approval_hash_leaves_out_receipts(self):
        plan = {"kind": "budget", "changes": [{"account": "123456", "from": 100, "to": 120}]}
        self.assertEqual(run.plan_hash(plan), run.plan_hash({**plan, "applied": True, "apply_results": []}))

    def test_without_a_sign_in_it_says_so_as_bob_expects(self):
        err = io.StringIO()
        with patch.dict(os.environ, {"BOB_SETTINGS": json.dumps({"api_base": "http://unused"}),
                                     "BOB_RESOURCE_ID": "123456"}, clear=False), redirect_stderr(err):
            os.environ.pop("BOB_SIGN_IN_FILE", None)
            code = run.main(["report", "--from", "2026-11-01", "--to", "2026-11-07"])
        self.assertEqual(code, 3)
        self.assertIn("BOB_ERROR_CODE=SIGN_IN_REQUIRED", err.getvalue())

    def test_summary_adds_up_the_pulled_reports_from_the_files_alone(self):
        import tempfile
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as data:
            Path(data, "report_a.csv").write_text("date,spend,clicks\n2026-11-01,10.5,3\n")
            Path(data, "report_b.csv").write_text("date,spend,clicks\n2026-11-02,4.5,2\n")
            out = io.StringIO()
            with patch.dict(os.environ, {"BOB_DATA_DIR": data}), redirect_stdout(out):
                self.assertEqual(run.main(["summary"]), 0)
        self.assertIn("2 reports: spend 15, clicks 5", out.getvalue())


if __name__ == "__main__":
    unittest.main()
