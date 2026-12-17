"""Public CLI contract tests for the datapull decomposition."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))


BOB_HANDLERS = {
    "run": "run_cli",
    "ledger": "ledger_cli",
    "resources": "resources_cli",
    "decision": "_decision",
    "log-signal": "log_signal_cmd",
    "session-debrief": "session_debrief",
    "self-improve": "self_improve",
    "resolve-dates": "cmd_resolve_dates",
    "snapshot-pull": "snapshot_pull",
}
# Google Ads' own commands (packages/google_ads/tools/cli.py), run as `./bob <command>` in a chat that has it.
GOOGLE_HANDLERS = {
    "brief": "_run",
    "analysis": "analysis",
    "metric-values": "metric_values",
    "bid-budget-validate": "bid_budget_validate",
    "bid-budget-propose": "bid_budget_propose",
    "creative-copy-propose": "creative_copy_propose",
    "fetch": "fetch",
    "bootstrap": "bootstrap",
    "log-pull": "log_pull_cmd",
    "aggregate": "aggregate",
    "validate-manual": "validate_manual",
    "check-config": "check_config",
    "compare-weeks": "compare_weeks",
    "compare-months": "compare_months",
    "slice-campaigns": "slice_campaigns",
    "data-manifest": "data_manifest",
    "slice-creatives": "slice_creatives",
    "suggest-creative-copy": "suggest_creative_copy",
    "suggest-static-banners": "suggest_static_banners",
    "suggest-static-variants": "suggest_static_variants",
    "static-variants-propose": "static_variants_propose",
    "bid-budget-recommend": "bid_budget_recommend",
    "bid-budget-retrospective": "bid_budget_retrospective",
}


def command_parsers(parser=None):
    from lib.bob.cli import build_parser as bob_parser
    parser = parser or bob_parser()
    subcommands = next(action for action in parser._actions if action.dest == "command")
    return parser, subcommands.choices


def google_parsers():
    from packages.google_ads.tools.cli import build_parser
    return command_parsers(build_parser())


class CliContractTests(unittest.TestCase):



    def test_datapull_remains_a_direct_executable(self):
        environment = dict(os.environ)
        environment["BOB_TODAY"] = "2026-06-18"
        result = subprocess.run(
            [sys.executable, str(ROOT / "lib" / "datapull.py"), "resolve-dates", "--period", "yesterday"],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2026-06-17", result.stdout)

    def test_no_argument_output_remains_the_command_map(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "lib" / "datapull.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        from lib.bob.cli import _COMMAND_MAP
        self.assertEqual(result.stdout, _COMMAND_MAP)

    def test_the_launcher_runs_the_installed_python_and_never_downloads(self):
        """The ./bob the server image writes (Dockerfile), run with nothing else on the PATH: no uv, no internet."""
        import os
        import subprocess
        import tempfile
        from unittest.mock import patch
        from lib.bob import support as core
        with tempfile.TemporaryDirectory() as tmp, patch.object(core, "ROOT", Path(tmp)):
            core._write_bob_launcher()
            run = lambda: subprocess.run([str(Path(tmp) / "bob"), "ledger", "--days", "1"], capture_output=True, text=True,
                                         env={"PATH": "/usr/bin:/bin", "HOME": tmp}, cwd=tmp)
            missing = run()
            python = Path(tmp) / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            os.chmod(python, 0o755)
            found = run()
            self.assertEqual((missing.returncode, found.returncode), (1, 0))
            self.assertIn("not installed", missing.stderr)
            self.assertEqual(found.stdout.split()[1:], ["ledger", "--days", "1"])
            self.assertTrue(found.stdout.split()[0].endswith("/lib/datapull.py"))


if __name__ == "__main__":
    unittest.main()


