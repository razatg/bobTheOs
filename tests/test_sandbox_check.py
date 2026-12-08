import unittest
from unittest.mock import patch

from server import sandbox_check


class SandboxCheckTests(unittest.TestCase):
    def test_every_real_sandbox_is_run_and_a_failure_is_named(self):
        ran = []

        def fake_run(argv):
            ran.append(argv)
            return "bwrap: Can't mount proc on /proc: Operation not permitted" if argv[0] == "codex" else None

        with patch.object(sandbox_check.sys, "platform", "linux"), \
             patch.object(sandbox_check.shutil, "which", return_value="/usr/bin/x"), \
             patch.object(sandbox_check, "_run", side_effect=fake_run), \
             patch.object(sandbox_check, "_plugin_argv", return_value=["bwrap", "--proc", "/proc", "true"]):
            results = sandbox_check.checks()
        self.assertEqual(set(results), {"bubblewrap", "plugins", "codex"})
        self.assertIn(["codex", "sandbox", "--", "true"], ran)
        self.assertEqual(sandbox_check.broken(results), {"codex": "bwrap: Can't mount proc on /proc: Operation not permitted"})

    def test_startup_refuses_when_one_sandbox_is_broken(self):
        with patch.object(sandbox_check, "checks", return_value={"codex": {"ok": False, "error": "no proc"},
                                                                 "plugins": {"ok": True}}), \
             patch("sys.stderr"):
            self.assertEqual(sandbox_check.main(), 1)
        with patch.object(sandbox_check, "checks", return_value={"codex": {"ok": True}}):
            self.assertEqual(sandbox_check.main(), 0)

    def test_skipped_off_linux(self):
        with patch.object(sandbox_check.sys, "platform", "darwin"):
            self.assertEqual(sandbox_check.broken(sandbox_check.checks()), {})


if __name__ == "__main__":
    unittest.main()
