"""Making an approved proposal live (kernel.runtime.make_live): the kernel, not the plugin, checks approval and
permission, hands the user's own sign-in and the proposal to the run, and records receipts."""

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

from kernel.memory.decisions.records import database, get
from kernel.runtime.make_live import (SHOWN, MakeLiveError, Request, check_plan, for_agent, make_live, plan_hash,
                                      settle)

# A plugin whose apply command does what its proposal's `mode` says, so each outcome can be tested.
PLUGIN = textwrap.dedent('''
    import json, os, pathlib, sys
    plan = json.loads(pathlib.Path(os.environ["BOB_PROPOSAL_FILE"]).read_text())
    sign_in = json.loads(pathlib.Path(os.environ["BOB_SIGN_IN_FILE"]).read_text())
    result = pathlib.Path(os.environ["BOB_RESULT_DIR"]) / "result.json"
    image = pathlib.Path(plan["files"][plan["changes"][0]["image"]]).read_text() if plan.get("files") else ""
    def report(receipts, complete):
        result.write_text(json.dumps({"receipts": receipts, "complete": complete, "summary": "done"}))
    mode = plan["mode"]
    if mode == "silent":
        sys.exit(3)
    report([{"change": 1, "status": "pending"}], False)
    if mode == "crash":
        sys.exit(1)
    status = "error" if mode == "partial" else "ok"
    report([{"change": 1, "status": "ok", "token": sign_in["refresh_token"], "image": image},
            {"change": 2, "status": status}], status == "ok")
''')


class MakeLiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = root / "state"
        plugin = root / "plugin"
        plugin.mkdir()
        (plugin / "apply.py").write_text(PLUGIN)
        (plugin / "package.yaml").write_text(textwrap.dedent('''
            name: thing
            use_when: test
            sign_in:
              oauth2: {authorize_url: "https://auth.example/a", token_url: "https://auth.example/t", scopes: [ads]}
              app: {client_id: Client ID, client_secret: Client secret}
            commands:
              report: python apply.py
              thing-apply: python apply.py
        '''))
        resource = root / "resources" / "acct"
        packages = root / "packages.json"
        packages.write_text(json.dumps({"thing": {
            "home": str(plugin), "manifest": str(plugin / "package.yaml"), "package_dir": str(plugin),
            "python": sys.executable, "resources": {"Acct": str(resource)},
            "resource_info": {"Acct": {"external_id": "123-456"}}}}))
        secrets = root / "secrets"
        secrets.mkdir()
        (secrets / "sign-ins.json").write_text(json.dumps({"thing": {"refresh_token": "user-token"}}))
        self.wiki = self.state / "wiki" / "123456"
        self.wiki.mkdir(parents=True)
        (self.wiki / "new.png").write_text("image bytes")
        self.env = {"BOB_PACKAGES_FILE": str(packages), "BOB_STATE_ROOT": str(self.state),
                    "BOB_SIGN_INS_FILE": str(secrets / "sign-ins.json"), "BOB_ACCOUNT_PERMISSION": "read_write",
                    "BOB_PACKAGE_SANDBOX": "process"}

    def tearDown(self):
        self.tmp.cleanup()

    def proposal(self, mode="live", **fields):
        plan = {"mode": mode, "changes": [{"change": 1, "image": str(self.wiki / "new.png")}, {"change": 2}],
                "files": [str(self.wiki / "new.png")], **fields}
        path = self.wiki / "plan.yaml"
        path.write_text(yaml.safe_dump(plan))
        return path, plan_hash(plan)

    def go(self, path, approval, command="thing-apply", **env):
        return make_live(Request("thing", command, str(path), approval), {**self.env, **env})

    def saved(self, path):
        return yaml.safe_load(path.read_text())

    def test_an_approved_proposal_runs_with_the_users_sign_in_and_its_files_and_keeps_its_receipts(self):
        path, approval = self.proposal()
        result = self.go(path, approval)
        self.assertTrue(result["live"])
        plan = self.saved(path)
        self.assertTrue(plan["applied"])
        self.assertEqual(plan["applied_by"], "thing-apply")
        self.assertEqual(plan["apply_results"][0]["token"], "user-token")
        self.assertEqual(plan["apply_results"][0]["image"], "image bytes")
        self.assertEqual(plan_hash(plan), approval)   # receipts never change what was approved

    def test_nothing_runs_unless_the_exact_proposal_was_approved(self):
        path, approval = self.proposal()
        for wrong in ("", "0" * 64):
            with self.assertRaisesRegex(MakeLiveError, "not the proposal the user approved"):
                self.go(path, wrong)
        self.assertNotIn("apply_results", self.saved(path))

    def test_a_live_proposal_is_never_sent_again(self):
        path, approval = self.proposal()
        self.go(path, approval)
        with self.assertRaisesRegex(MakeLiveError, "already live"):
            self.go(path, approval)

    def test_a_run_that_stops_mid_change_leaves_it_unknown_and_blocks_a_retry(self):
        path, approval = self.proposal("crash")
        result = self.go(path, approval)
        self.assertFalse(result["live"])
        self.assertEqual([r["status"] for r in self.saved(path)["apply_results"]], ["unknown"])
        self.assertFalse(self.saved(path)["applied"])
        with self.assertRaisesRegex(MakeLiveError, "unknown outcome"):
            self.go(path, approval)

    def test_a_partial_run_keeps_each_changes_outcome_and_may_be_retried(self):
        path, approval = self.proposal("partial")
        result = self.go(path, approval)
        self.assertFalse(result["live"])
        self.assertEqual([r["status"] for r in result["receipts"]], ["ok", "error"])
        self.assertFalse(self.saved(path)["applied"])
        check_plan(self.saved(path), approval)   # the same approval still covers the retry

    def test_the_agent_is_told_counts_and_the_changes_not_live_when_there_are_many(self):
        few = [{"status": "ok"}, {"status": "error", "error": "refused"}]
        self.assertEqual(for_agent(few), {"counts": {"ok": 1, "error": 1}, "receipts": few})
        many = [{"status": "ok", "id": n} for n in range(500)] + \
            [{"status": "failed", "id": n} for n in range(500, 500 + SHOWN + 10)]
        told = for_agent(many)
        self.assertEqual(told["counts"], {"ok": 500, "failed": SHOWN + 10})
        self.assertEqual([r["id"] for r in told["receipts"]], list(range(500, 500 + SHOWN)))
        self.assertIn(f"{len(many) - SHOWN} of {len(many)} receipts", told["not_shown"])

    def test_a_run_without_a_report_sent_nothing_and_changes_nothing(self):
        path, approval = self.proposal("silent")
        before = path.read_text()
        with self.assertRaisesRegex(MakeLiveError, "before sending anything"):
            self.go(path, approval)
        self.assertEqual(path.read_text(), before)

    def test_permission_is_checked_now_and_writes_can_be_switched_off(self):
        path, approval = self.proposal()
        with self.assertRaisesRegex(MakeLiveError, "READ access"):
            self.go(path, approval, BOB_ACCOUNT_PERMISSION="read")
        with self.assertRaisesRegex(MakeLiveError, "switched off"):
            self.go(path, approval, BOB_DISABLE_WRITES="1")
        self.assertNotIn("apply_results", self.saved(path))

    def test_a_user_who_has_not_signed_in_is_told_to(self):
        path, approval = self.proposal()
        (Path(self.env["BOB_SIGN_INS_FILE"])).write_text(json.dumps({}))
        with self.assertRaisesRegex(MakeLiveError, "needs your own sign-in"):
            self.go(path, approval)

    def test_only_an_apply_command_of_the_plugin_runs(self):
        path, approval = self.proposal()
        for command in ("report", "other-apply"):
            with self.assertRaisesRegex(MakeLiveError, "not a command of thing that makes changes live"):
                self.go(path, approval, command=command)

    def test_a_proposal_must_be_in_the_conversation_with_its_files(self):
        _, approval = self.proposal()
        with self.assertRaisesRegex(MakeLiveError, "not a file in this conversation"):
            self.go("/etc/hosts", approval)
        path, approval = self.proposal(files=["/etc/hosts"])
        with self.assertRaisesRegex(MakeLiveError, "lists /etc/hosts"):
            self.go(path, approval)

    def test_a_decision_about_the_proposal_learns_it_was_approved_and_what_happened(self):
        records = [{"decision_id": "d1", "prediction": {"days": 7}, "proposal": "wiki/123456/plan.yaml"},
                   {"decision_id": "d2", "prediction": {"days": 7}, "proposal": "wiki/123456/another-plan.yaml"}]
        with database(self.state, "123456") as db:
            for record in records:
                db.execute("INSERT INTO decisions VALUES (?,?,?)", (record["decision_id"], "2026-12-01", json.dumps(record)))
        path, approval = self.proposal()
        self.go(path, approval)
        decision = get(self.state, "123456", "d1")
        self.assertEqual(decision["human"]["plan_hash"], approval)
        self.assertTrue(decision["execution"]["complete"])
        self.assertEqual(len(decision["execution"]["results"]), 2)
        self.assertNotIn("execution", get(self.state, "123456", "d2"))


class SettleTests(unittest.TestCase):
    def test_live_only_when_complete_finished_and_every_receipt_live(self):
        found = {"receipts": [{"status": "ok"}, {"status": "replaced"}], "complete": True}
        self.assertTrue(settle({}, found, 0, "x-apply", "now")["applied"])
        self.assertFalse(settle({}, found, 2, "x-apply", "now")["applied"])
        self.assertFalse(settle({}, dict(found, complete=False), 0, "x-apply", "now")["applied"])
        held = {"receipts": [{"status": "ok"}, {"status": "held"}], "complete": True}
        self.assertFalse(settle({}, held, 0, "x-apply", "now")["applied"])

    def test_an_unknown_or_missing_outcome_is_unknown(self):
        plan = settle({}, {"receipts": [{"status": "sent?"}, "junk"], "complete": True}, 0, "x-apply", "now")
        self.assertEqual([r["status"] for r in plan["apply_results"]], ["unknown", "unknown"])
        self.assertFalse(plan["applied"])
        plan = settle({}, {"complete": True}, 0, "x-apply", "now")
        self.assertEqual(plan["apply_results"][0]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
