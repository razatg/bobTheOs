import subprocess
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from kernel.memory.ledger import KERNEL_KINDS
from lib.bob.mcp import server


class ApplyToolTests(unittest.TestCase):
    def test_apply_commands_come_from_built_in_plugins_that_run_as_bob(self):
        found = server.apply_commands()
        self.assertEqual(set(found["google-ads"]), {"bid-budget-apply", "creative-copy-apply", "static-variants-apply"})
        self.assertNotIn("meta-ads", found)   # its commands run in its own sandbox, through bob_plugin_run

    def test_only_an_apply_command_runs(self):
        with self.assertRaisesRegex(ToolError, "not an apply command"):
            server.bob_apply("google-ads", "brief --focus creative", user_approved=True)
        with self.assertRaisesRegex(ToolError, "not an apply command"):
            server.bob_apply("meta-ads", "call", user_approved=True)

    def test_nothing_runs_without_the_users_approval(self):
        with patch.object(server.subprocess if hasattr(server, "subprocess") else subprocess, "run") as run:
            with self.assertRaisesRegex(ToolError, "approval"):
                server.bob_apply("google-ads", "creative-copy-apply --plan p.yaml")
        run.assert_not_called()

    def test_an_approved_apply_runs_the_bob_command_and_answers_its_prompt(self):
        done = subprocess.CompletedProcess([], 0, stdout="Applied 18 of 18", stderr="")
        with patch("subprocess.run", return_value=done) as run:
            result = server.bob_apply("google-ads", "creative-copy-apply --plan p.yaml", user_approved=True)
        argv = run.call_args.args[0]
        self.assertEqual(argv[-3:], ["creative-copy-apply", "--plan", "p.yaml"])
        self.assertTrue(argv[1].endswith("lib/datapull.py"))
        self.assertEqual(run.call_args.kwargs["input"], "y\n")
        self.assertEqual(result["output"], "Applied 18 of 18")

    def test_a_failed_apply_is_an_error_not_a_result(self):
        done = subprocess.CompletedProcess([], 1, stdout="", stderr="NameResolutionError")
        with patch("subprocess.run", return_value=done):
            with self.assertRaisesRegex(ToolError, "NameResolutionError"):
                server.bob_apply("google-ads", "creative-copy-apply --plan p.yaml", user_approved=True)

    def test_a_successful_apply_is_a_receipt_in_the_ledger(self):
        self.assertEqual(KERNEL_KINDS["bob_apply"], "receipt")
