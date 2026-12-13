"""What the kernel gives every plugin run, the same for any plugin: its resource's wiki folder to work on (saved back
only when the run succeeds), `./bob <command>` finding the plugin that declares it, a run without the user's
sign-in where none is at hand, and the brief's memory part on top of the plugin's own."""

import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime import cli, handover

PLUGIN = """
name: planner
contract: ver_1.0
use_when: Plans.
wiki: {wiki}
sign_in:
  oauth2: {{authorize_url: https://a.example.com/auth, token_url: https://a.example.com/token, scopes: [x]}}
  app: {{client_id: Client ID, client_secret: {{label: Client secret, secret: true}}}}
commands:
  plan: python plan.py
  brief: python brief.py
  fail: python fail.py
  plan-apply: python apply.py
"""

# Writes the plan it is told to, reads the account notes, and reports what it was handed.
PLAN = r'''
import json, os, sys
from pathlib import Path
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
target = Path(args["--output"])
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text("plan for " + os.environ.get("BOB_RESOURCE_NAME", "?"))
notes = Path(os.environ["BOB_WIKI_DIR"]) / "About.md"
print(json.dumps({"wrote": str(target), "notes": notes.read_text(), "today": os.environ.get("BOB_TODAY", ""),
                  "sign_in": bool(os.environ.get("BOB_SIGN_IN_FILE"))}))
'''
FAIL = r'''
import os, sys
from pathlib import Path
(Path(os.environ["BOB_WIKI_DIR"]) / "half-done.md").write_text("partial")
sys.exit(3)
'''
APPLY = 'from pathlib import Path; Path("applied.txt").write_text("changed")\n'
BRIEF = 'import json; print(json.dumps({"performance": {"cost": 10}, "entities": ["42"]}))\n'


class PluginRunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.shared = self.root / "shared"
        self.wiki = self.shared / "clients" / "c1" / "wiki" / "acct-1"
        self.wiki.mkdir(parents=True)
        (self.wiki / "About.md").write_text("Account rules.")
        self.resource = self.shared / "resources" / "c1" / "r1"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.env = {"BOB_SHARED_STATE_ROOT": str(self.shared), "BOB_CLIENT_INSTANCE_ID": "c1",
                    "BOB_STATE_ROOT": str(self.root / "state"), "BOB_PACKAGE_SANDBOX": "process", "BOB_TODAY": "2026-11-30"}
        self.packages = {"planner": self.plugin("planner", "write")}

    def plugin(self, folder: str, wiki: str) -> dict:
        home = self.root / folder
        home.mkdir(exist_ok=True)
        (home / "package.yaml").write_text(PLUGIN.format(wiki=wiki))
        for name, text in (("plan.py", PLAN), ("fail.py", FAIL), ("brief.py", BRIEF), ("apply.py", APPLY)):
            (home / name).write_text(text)
        return {"home": str(home), "package_dir": str(home), "manifest": str(home / "package.yaml"),
                "python": os.sys.executable, "resources": {"Demand": str(self.resource)},
                "resource_info": {"Demand": {"external_id": "acct-1", "wiki_folder": "acct-1", "settings": {}}}}

    def run_bob(self, argv: list[str]) -> tuple[int | None, str, str]:
        packages = self.root / "packages.json"
        packages.write_text(json.dumps(self.packages))
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {**self.env, cli.ENV_PACKAGES: str(packages)}), \
                contextlib.chdir(self.workspace), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.run_declared(argv)
        return code, out.getvalue(), err.getvalue()

    def test_a_run_works_on_a_copy_of_its_wiki_folder_and_bob_saves_back_what_it_added(self):
        code, out, err = self.run_bob(["plan", "--output", str(self.wiki / "plans" / "week.md")])
        self.assertEqual(code, 0, err)
        self.assertEqual((self.wiki / "plans" / "week.md").read_text(), "plan for Demand")
        report = json.loads(out.splitlines()[0])
        self.assertEqual(report["wrote"], "wiki/acct-1/plans/week.md")   # its copy's path, written as the wiki's
        self.assertEqual((report["notes"], report["today"]), ("Account rules.", "2026-11-30"))
        self.assertIn("Saved to the wiki:\n  wiki/acct-1/plans/week.md", out)
        logged = json.loads((self.resource / "logs" / handover.WIKI_LOG).read_text())
        self.assertEqual((logged["command"], logged["files"]), ("plan", ["plans/week.md"]))
        self.assertEqual(sorted(p.name for p in (self.resource / "results").rglob("*") if p.parent.name == "wiki"), [])

    def test_a_failed_run_saves_nothing_and_a_read_only_plugin_never_writes(self):
        code, _, _ = self.run_bob(["fail"])
        self.assertEqual(code, 3)
        self.assertFalse((self.wiki / "half-done.md").exists())
        self.packages = {"planner": self.plugin("reader", "read")}
        code, _, err = self.run_bob(["plan", "--output", str(self.wiki / "plans" / "week.md")])
        self.assertEqual(code, 0, err)
        self.assertFalse((self.wiki / "plans").exists())

    def test_a_link_in_the_wiki_folder_is_not_handed_over_or_written_through(self):
        outside = self.root / "outside.md"
        outside.write_text("not the account's")
        (self.wiki / "linked.md").symlink_to(outside)
        code, out, err = self.run_bob(["plan", "--output", str(self.wiki / "linked.md")])
        self.assertEqual(code, 2)
        self.assertIn("is a link", err)
        self.assertEqual(outside.read_text(), "not the account's")

    def test_bob_finds_the_plugin_that_declares_a_command_and_asks_when_two_do(self):
        self.assertIsNone(self.run_bob(["nothing-declares-this"])[0])
        self.packages["twin"] = self.plugin("twin", "write")
        code, _, err = self.run_bob(["plan", "--output", "x.md"])
        self.assertEqual(code, 2)
        self.assertIn("plan is a command of planner, twin: run it as ./bob run <plugin> plan", err)

    def test_a_command_that_makes_changes_live_runs_only_through_make_live(self):
        code, _, err = self.run_bob(["plan-apply"])
        self.assertEqual(code, 2)
        self.assertIn("runs only through the bob_make_live tool", err)
        packages = self.root / "packages.json"
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {**self.env, cli.ENV_PACKAGES: str(packages)}), \
                contextlib.chdir(self.workspace), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.run_package_command(argparse.Namespace(package_name="planner", package_command="python",
                                                              list=False, args=["apply.py"]))   # its code as written
        self.assertEqual(code, 2)
        self.assertIn("makes changes live", err.getvalue())
        self.assertFalse((self.root / "planner" / "applied.txt").exists())

    def test_only_a_command_marked_needs_network_gets_the_network(self):
        home = self.root / "planner"
        (home / "package.yaml").write_text(PLUGIN.format(wiki="write").replace("contract: ver_1.0", "contract: ver_1.2")
                                           .replace("  plan: python plan.py", "  plan: {run: python plan.py, needs: network}")
                                           + "network: [api.example.com]\n")
        given = {}

        def run_command(manifest, package_dir, resource, command, args, **kwargs):
            given[command] = kwargs["extras"].network
            from kernel.runtime.run import RunResult
            return RunResult(command=command, exit_code=0, stdout="{}", stderr="", seconds=0, sandbox="process")

        with patch.object(cli, "run_command", run_command):
            for command in ("plan", "brief"):
                self.run_bob([command, "--output", "x.md"])
        self.assertEqual(given, {"plan": True, "brief": False})   # brief works on files alone: no network

    def test_without_a_sign_in_a_run_goes_ahead_and_making_a_change_live_stops(self):
        code, out, _ = self.run_bob(["plan", "--output", "x.md"])
        self.assertEqual((code, json.loads(out.splitlines()[0])["sign_in"]), (0, False))
        manifest = load_manifest_text(PLUGIN.format(wiki="write"))
        self.assertIsNone(handover._hand_sign_in(manifest, {}, "run", required=False))
        with self.assertRaisesRegex(handover.HandoverError, "needs your own sign-in"):
            handover._hand_sign_in(manifest, {}, "run", required=True)

    def test_the_brief_is_the_plugins_own_part_with_the_memory_part_added(self):
        from kernel.memory import commands
        packages = self.root / "packages.json"
        packages.write_text(json.dumps({"planner": dict(self.packages["planner"], focus="Demand")}))
        out = io.StringIO()
        with patch.dict(os.environ, {**self.env, cli.ENV_PACKAGES: str(packages)}), contextlib.chdir(self.workspace), \
                contextlib.redirect_stdout(out), patch.object(commands, "memory_brief",
                                                               return_value={"account_rules": "rules"}) as memory:
            commands._brief(argparse.Namespace(args=[]))
        brief = json.loads(out.getvalue())
        self.assertEqual((brief["performance"], brief["account_rules"]), ({"cost": 10}, "rules"))
        self.assertEqual(memory.call_args.args[1:], ("acct-1", {}, ["42"]))

    def test_wiki_access_is_read_or_write(self):
        with self.assertRaisesRegex(ManifestError, "wiki must be read or write"):
            load_manifest_text(PLUGIN.format(wiki="everything"))


class SandboxTests(unittest.TestCase):
    def test_the_sandbox_shows_a_plugins_own_environment_even_under_bobs_hidden_state(self):
        from kernel.runtime.run import ResourcePaths, _bwrap
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "state" / "packages" / "p1"
            package, env = home / "package", home / ".venv"
            (env / "bin").mkdir(parents=True)
            package.mkdir()
            (env / "bin" / "python").symlink_to("/usr/bin/env")      # a venv's python links outside it
            with patch.dict(os.environ, {"BOB_STATE_ROOT": str(Path(tmp) / "state")}):
                args = _bwrap(["python", "-V"], package, ResourcePaths(Path(tmp) / "r"), env / "bin" / "python")
        binds = {args[i + 1] for i, word in enumerate(args) if word == "--ro-bind"}
        self.assertIn(str(env.resolve()), binds)
        self.assertIn(str(package.resolve()), binds)
        self.assertLess(args.index("--tmpfs", args.index(str(Path(tmp) / "state")) - 1),
                        args.index(str(env.resolve())))           # hidden state first, then the environment shown


if __name__ == "__main__":
    unittest.main()
