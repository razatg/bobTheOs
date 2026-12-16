"""Bob says what each table a plugin saves holds, whatever the plugin."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel.runtime import cli, saved_tables

PLUGIN = "name: ads\nuse_when: Ads.\ncommands: {pull: python pull.py}\n"
PULL = """import json, os, pathlib
data = pathlib.Path(os.environ["BOB_DATA_DIR"])
(data / "raw").mkdir(exist_ok=True)
(data / "raw" / "nov.csv").write_text('campaign_name,clicks,cost,installs\\n"Pune, West",10,99.5,3\\nAgra,20,10,4\\n')
(data / "notes.json").write_text("{}")
print(json.dumps({"ok": True}))
"""


class SavedTablesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        home = self.root / "ads"
        (home / "package").mkdir(parents=True)
        (home / "manifest.yaml").write_text(PLUGIN)
        (home / "package" / "pull.py").write_text(PULL)
        (self.root / "main" / "data").mkdir(parents=True)
        (self.root / "main" / "data" / "older.csv").write_text("a\n1\n")
        packages = self.root / "packages.json"
        packages.write_text(json.dumps({"ads": {"home": str(home), "python": sys.executable,
                                                "resources": {"Main": str(self.root / "main")}}}))
        env = patch.dict(os.environ, {"BOB_PACKAGES_FILE": str(packages), "BOB_PACKAGE_SANDBOX": "process",
                                      "BOB_EXPLORATION_DIR": str(self.root / "work" / "x")})
        env.start()
        self.addCleanup(env.stop)
        (self.root / "work").mkdir()

    def test_the_plugin_tool_says_what_each_saved_table_holds_and_leaves_the_output_alone(self):
        from lib.bob.mcp.server import bob_plugin_run

        result = bob_plugin_run("ads", "pull --from 2026-11-01 --to 2026-11-30")
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(json.loads(result["output"]), {"ok": True})                     # still JSON
        self.assertEqual(result["error"], "")
        self.assertIn("Tables saved by ads for Main, command `pull --from 2026-11-01 --to 2026-11-30`", result["saved"])
        self.assertIn("nov.csv: 2 rows. Columns, in order: campaign_name, clicks, cost, installs", result["saved"])
        self.assertNotIn("older.csv", result["saved"])                                   # only what this run saved
        self.assertNotIn("notes.json", result["saved"])

    def test_a_command_bob_reads_itself_gets_only_what_the_plugin_printed(self):
        code, out, err = cli.run_captured("ads", "pull", [])
        self.assertEqual((code, json.loads(out), err), (0, {"ok": True}, ""))

    def test_a_broken_or_empty_file_and_long_lists_stay_short(self):
        files = []
        for n in range(saved_tables.MOST_TABLES + 3):
            files.append(self.root / f"t{n:02}.csv")
            files[-1].write_text("" if n == 0 else "a,b\n1,2\n")
        text = saved_tables.describe(files, "ads", "Main", ["pull", "--question", "x" * 500])
        self.assertIn("t00.csv: empty", text)
        self.assertIn("and 3 more", text)
        self.assertNotIn("x" * 100, text)
        self.assertEqual(saved_tables.describe([self.root / "gone.csv"], "ads", "", ["pull"]), "")


if __name__ == "__main__":
    unittest.main()
