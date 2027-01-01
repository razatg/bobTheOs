"""What the kernel gives every plugin run, the same for any plugin: the files named for it, its proposal or page saved
when it succeeds, `./bob <command>` finding the plugin that declares it, and a run without the user's sign-in where none
is at hand."""

import argparse
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel.catalog.manifest import load_manifest_text
from kernel.runtime import cli, handover
from kernel.runtime.make_live import plan_hash

PLUGIN = """
name: planner
contract: ver_1.0
use_when: Plans.
sign_in:
  oauth2: {{authorize_url: https://a.example.com/auth, token_url: https://a.example.com/token, scopes: [x]}}
  app: {{client_id: Client ID, client_secret: {{label: Client secret, secret: true}}}}
commands:
  plan: python plan.py
  brief: python brief.py
  fail: python fail.py
  plan-apply: python apply.py
"""

# Reads the file it is handed, keeps one of its own, and proposes what it says.
PLAN = r'''
import json, os, sys
from pathlib import Path
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
(Path(os.environ["BOB_DATA_DIR"]) / "kept.json").write_text("[1]")
given = Path(args["--changes"]).read_text() if "--changes" in args else "[1]"
Path(os.environ["BOB_RESULT_DIR"], "image.png").write_text("picture")
Path(os.environ["BOB_RESULT_DIR"], "result.json").write_text(json.dumps({"kind": "proposal", "title": "Plan", "body": given,
    "files": ["image.png"], "proposal": {"changes": json.loads(given), "files": ["image.png"]}}))
print(json.dumps({"given": given, "today": os.environ.get("BOB_TODAY", ""), "sign_in": bool(os.environ.get("BOB_SIGN_IN_FILE"))}))
'''
FAIL = r'''
import json, os, sys
from pathlib import Path
Path(os.environ["BOB_RESULT_DIR"], "result.json").write_text(json.dumps({"kind": "analysis", "title": "Half done", "body": "x"}))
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
        self.packages = {"planner": self.plugin("planner")}

    def plugin(self, folder: str) -> dict:
        home = self.root / folder
        home.mkdir(exist_ok=True)
        (home / "package.yaml").write_text(PLUGIN.format())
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

    def test_a_file_made_in_the_chat_or_by_another_run_becomes_a_proposal_bob_saves(self):
        (self.workspace / "chosen.json").write_text('[{"id": 1}]')
        kept = self.resource / "data" / "kept.json"
        for given, expected in (("chosen.json", [{"id": 1}]), (str(kept), [1])):
            with self.subTest(given):
                code, out, err = self.run_bob(["plan", "--changes", given])
                self.assertEqual(code, 0, err)
                plan, approval = re.search(r"bob_make_live with plan (\S+) and approval_hash (\w+)", out).groups()
                saved = self.shared / "clients" / "c1" / plan
                self.assertEqual(json.loads(saved.read_text())["changes"], expected)
                self.assertEqual(plan_hash(json.loads(saved.read_text())), approval)
                self.assertEqual((saved.parent / "image.png").read_text(), "picture")
        pages = list((self.shared / "clients").rglob("proposals/*.md"))
        self.assertEqual(len(pages), 2)     # the same title never replaces one

    def test_a_failed_run_saves_nothing(self):
        self.assertEqual(self.run_bob(["fail"])[0], 3)
        self.assertEqual([path.name for path in self.wiki.rglob("*.md")], ["About.md"])

    def test_bob_finds_the_plugin_that_declares_a_command_and_asks_when_two_do(self):
        self.assertIsNone(self.run_bob(["nothing-declares-this"])[0])
        self.packages["twin"] = self.plugin("twin")
        code, _, err = self.run_bob(["plan", "--unused", "x.md"])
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
        (home / "package.yaml").write_text(PLUGIN.format().replace("contract: ver_1.0", "contract: ver_1.2")
                                           .replace("  plan: python plan.py", "  plan: {run: python plan.py, needs: network}")
                                           + "network: [api.example.com]\n")
        given = {}

        def run_command(manifest, package_dir, resource, command, args, **kwargs):
            given[command] = kwargs["extras"].network
            from kernel.runtime.run import RunResult
            return RunResult(command=command, exit_code=0, stdout="{}", stderr="", seconds=0, sandbox="process")

        with patch.object(cli, "run_command", run_command):
            for command in ("plan", "brief"):
                self.run_bob([command, "--unused", "x.md"])
        self.assertEqual(given, {"plan": True, "brief": False})   # brief works on files alone: no network

    def test_without_a_sign_in_a_run_goes_ahead_and_making_a_change_live_stops(self):
        code, out, _ = self.run_bob(["plan", "--unused", "x.md"])
        self.assertEqual((code, json.loads(out.splitlines()[0])["sign_in"]), (0, False))
        manifest = load_manifest_text(PLUGIN.format())
        self.assertIsNone(handover._hand_sign_in(manifest, {}, "run", required=False))
        with self.assertRaisesRegex(handover.HandoverError, "needs your own sign-in"):
            handover._hand_sign_in(manifest, {}, "run", required=True)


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


class PlanFirstTests(unittest.TestCase):
    """A turn's first plugin command waits for its plan (bob_eval), unless the Admin turned that off."""

    def setUp(self):
        from lib.bob.mcp import server
        self.server = server
        server.PLAN.clear()
        self.addCleanup(server.PLAN.clear)
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "review.py").write_text("print(1)\n")
        for own in ("AGENTS.md", "CLAUDE.md", "SOUL.md", "bob"):    # Bob's, rewritten each turn: not listed
            (self.folder / own).write_text("Bob's own")
        (self.folder / "plugins").mkdir()
        (self.folder / "plugins" / "SKILL.md").write_text("not the conversation's own")
        env = patch.dict(os.environ, {"BOB_EXPLORATION_DIR": str(self.folder / ".wings-it"), "BOB_PLAN_REQUIRED": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.ran = []
        runs = patch.object(cli, "run_package_command", lambda args, **_: self.ran.append(args.package_command) or 0)
        runs.start()
        self.addCleanup(runs.stop)

    def plan(self, **changes):
        return self.server.bob_eval(**{"asked": "which bids to change", "data": "campaign_daily, 21 days",
                                      "approach": "references/bid-budget-algorithm.md", "deliver": "a table", **changes})

    def test_a_command_before_the_plan_is_refused_and_runs_nothing(self):
        from mcp.server.mcpserver.exceptions import ToolError
        with self.assertRaisesRegex(ToolError, "Plan first: call bob_eval"):
            self.server.bob_plugin_run("google-ads-dist", "fetch --all")
        self.assertEqual(self.ran, [])
        self.assertEqual(self.server.bob_plugin_run("google-ads-dist", "help")["exit_code"], 0)   # help always runs

    def test_after_the_plan_commands_run_and_the_reply_lists_what_is_here(self):
        reply = self.plan()
        self.assertEqual(reply["planned"], "yes")
        self.assertEqual([name.split(" (")[0] for name in reply["already_here"]], ["review.py"])
        self.assertEqual(len(reply["check"]), 3)
        self.assertIn("nobody approves a plan", reply["next"].lower())
        self.assertNotIn("note", self.server.bob_plugin_run("google-ads-dist", "fetch --all"))
        self.assertEqual(self.ran, ["fetch"])
        self.assertEqual(self.plan()["planned"], "already, for this turn")
        self.assertEqual(self.plan(data="campaign_daily, 7 days")["planned"], "revised")

    def test_with_the_rule_off_commands_run_and_ask_for_a_plan(self):
        os.environ["BOB_PLAN_REQUIRED"] = "0"
        answer = self.server.bob_plugin_run("google-ads-dist", "fetch --all")
        self.assertEqual(self.ran, ["fetch"])
        self.assertIn("bob_eval", answer["note"])


class ParallelRunTests(unittest.TestCase):
    def test_two_runs_at_once_each_get_their_own_output(self):
        """The agent ran two fetches at once; the first ended while the second ran, and the second's error was lost
        (the output was switched for the whole process, then switched back)."""
        import sys
        import threading

        from lib.bob.mcp import server

        first_started, second_started, first_done = threading.Event(), threading.Event(), threading.Event()

        def run_package_command(args, saved=None, out=None, err=None):
            # like the real one: prints when the run ends, to the streams given, else the process's at that moment
            if args.package_command == "slow":
                first_started.set()
                second_started.wait(5)      # still running when the second starts
                print("slow rows", file=out or sys.stdout)
                return 0
            second_started.set()
            first_done.wait(5)              # prints only after the slow run has ended, as in the chat
            print("error: give your query another name", file=err or sys.stderr)
            return 1

        answers = {}
        with patch.object(cli, "run_package_command", run_package_command):
            slow = threading.Thread(target=lambda: answers.update(slow=server.bob_plugin_run("p", "slow")))
            slow.start()
            first_started.wait(5)
            failing = threading.Thread(target=lambda: answers.update(failing=server.bob_plugin_run("p", "fetch")))
            failing.start()
            slow.join(5)
            first_done.set()
            failing.join(5)
        self.assertEqual(answers["slow"]["output"], "slow rows\n")
        self.assertEqual((answers["failing"]["exit_code"], answers["failing"]["error"]),
                         (1, "error: give your query another name\n"))


if __name__ == "__main__":
    unittest.main()
