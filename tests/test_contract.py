"""The plugin contract's own check (contract/check.py): the template passes it, and it says what is wrong."""

import shutil
import tempfile
import unittest
from pathlib import Path

from contract.check import check

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "contract" / "template"


def errors(report) -> list[str]:
    # A program missing from this machine (ffmpeg on a laptop) is about the machine, not the plugin.
    return [f.message for f in report.findings if f.level == "error" and "is not installed on this server" not in f.message]


class ContractCheckTests(unittest.TestCase):
    def copy(self) -> Path:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        return Path(shutil.copytree(TEMPLATE, tmp / "plugin", ignore=shutil.ignore_patterns("__pycache__")))

    def test_the_template_is_a_plugin_bob_accepts(self):
        report = check(TEMPLATE)
        self.assertEqual(errors(report), [], report.text())
        self.assertTrue(any("its test passed" in f.message for f in report.findings), report.text())

    def test_every_built_in_plugin_passes_its_checks(self):
        for manifest in sorted((ROOT / "packages").glob("*/package.yaml")):
            with self.subTest(plugin=manifest.parent.name):
                report = check(manifest.parent, built_in=True, run_tests=False)
                self.assertEqual(errors(report), [], report.text())

    def test_it_says_what_bob_would_refuse(self):
        plugin = self.copy()
        (plugin / "CHANGELOG.md").unlink()
        (plugin / "tools" / "summary.py").write_text((plugin / "tools" / "summary.py").read_text() + "\nimport kernel.dates\n")
        pyproject = plugin / "pyproject.toml"
        pyproject.write_text(pyproject.read_text().replace("dependencies = []", 'dependencies = ["requests"]'))
        found = "\n".join(errors(check(plugin)))
        for expected in ("CHANGELOG.md is missing", "pin each library", "imports kernel.dates"):
            self.assertIn(expected, found)

    def test_it_runs_the_plugins_test_and_checks_documented_arguments(self):
        plugin = self.copy()
        run = plugin / "run.py"
        run.write_text(run.read_text().replace('"--period"', '"--when"'))
        found = "\n".join(errors(check(plugin)))
        self.assertIn("documents --period, which its --help does not list", found)
        self.assertIn("its test failed", found)

    def test_a_folder_without_package_yaml_is_not_a_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn("no package.yaml here", "\n".join(errors(check(Path(tmp)))))


if __name__ == "__main__":
    unittest.main()
