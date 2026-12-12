"""Package contract: upload cleaning, drafting, checks, lifecycle, running commands and resource access."""

import io
import json

import yaml
import os
import sqlite3
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from kernel.catalog.check import check_package, has_errors
from kernel.catalog.draft import draft_package
from kernel.catalog.manifest import ManifestError, load_manifest_text, parse_manifest
from kernel.catalog.registry import SCHEMA as PACKAGE_SCHEMA, LifecycleError, PackageRegistry
from kernel.catalog.upload import LOCAL_SETTINGS, MACOS_METADATA, UploadError, classify, clean_archive, skills_root
from kernel.identity import resources as res
from kernel.runtime.run import ResourcePaths, RunError, build_argv, run_command
from kernel.memory import wiki
from kernel.runtime.workspace import ScopePackage, ScopeResource, prepare_workspace

SKILL = """---
name: sales-review
description: Answer monthly sales questions by region.
---
Run `tools/summarise.py` first. Never use `tools/save_notes.py`.
"""
SCRIPT = '''
import argparse, csv, json, os
from pathlib import Path

DEFAULT_RAW = Path("data/raw/sales.csv")

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", default=DEFAULT_RAW)
    parser.add_argument("--out", default="data/processed")
    parser.add_argument("--top", type=int, default=2)
    args = parser.parse_args()
    rows = list(csv.DictReader(open(args.raw)))
    Path(args.out).mkdir(parents=True, exist_ok=True)
    total = sum(int(r["units"]) for r in rows)
    (Path(args.out) / "total.json").write_text(json.dumps({"total": total}))
    leaked = [k for k in os.environ if "GOOGLE" in k or "SECRET" in k]
    print(f"total={total} top={args.top} leaked={leaked}")

if __name__ == "__main__":
    main()
'''
NOTES_SCRIPT = '''
import argparse
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument("--wiki", default=Path("wiki"))
if __name__ == "__main__":
    parser.parse_args()
'''
README = "# Sales\n\nMonthly sales by region.\n\n```text\nWhich region sold the most?\n```\n\n```text\nRefresh it.\n```\n"


def make_zip(path: Path, files: dict[str, str], links: tuple[str, ...] = ()) -> Path:
    with zipfile.ZipFile(path, "w") as bundle:
        for name, content in files.items():
            bundle.writestr(name, content)
        for name in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            bundle.writestr(info, "target")
    return path


SALES_MANIFEST = """name: sales
version: 1
contract: ver_1.1
owner: ops
use_when: Answer monthly sales questions by region.
inputs:
- name: raw
  description: sales.csv (uploaded with the package)
commands:
  summarise: python tools/summarise.py --raw {inputs.raw} --out {data}/processed
"""


def sales_files(prefix: str = "sales/", manifest: bool = True) -> dict[str, str]:
    """A plugin that works on someone's machine; with its package.yaml unless `manifest` is False."""
    return {
        **({f"{prefix}package.yaml": SALES_MANIFEST} if manifest else {}),
        f"{prefix}AGENTS.md": "# Sales guide\nUse tools/summarise.py.\n",
        f"{prefix}README.md": README,
        f"{prefix}.agents/skills/sales-review/SKILL.md": SKILL,
        f"{prefix}tools/summarise.py": SCRIPT,
        f"{prefix}tools/save_notes.py": NOTES_SCRIPT,
        f"{prefix}data/raw/sales.csv": "region,units\nnorth,5\nsouth,7\n",
        f"{prefix}data/processed/old.csv": "stale\n",
        f"{prefix}wiki/Index.md": "# old wiki\n",
        f"{prefix}.venv/bin/python": "binary",
        f"{prefix}.env": "SALES_DB=postgres://real",
        f"{prefix}.env.example": "SALES_DB=\n",
        f"{prefix}sales/report.py": "print('a package module')\n",
        f"{prefix}.DS_Store": "x",
        f"__MACOSX/{prefix}._README.md": "x",
    }


class MiniStore:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          CREATE TABLE client_instances (id TEXT PRIMARY KEY);
          CREATE TABLE users (id TEXT PRIMARY KEY, role TEXT);
          CREATE TABLE client_memberships (user_id TEXT, client_instance_id TEXT, status TEXT);
          INSERT INTO client_instances VALUES ('c1'), ('c2');
          INSERT INTO users VALUES ('admin', 'admin'), ('ana', 'member'), ('bo', 'member');
          INSERT INTO client_memberships VALUES ('ana', 'c1', 'approved'), ('bo', 'c2', 'approved');
        """)
        self.db.executescript(PACKAGE_SCHEMA + res.SCHEMA)

    def one(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, args=()):
        return self.db.execute(sql, args).fetchall()

    def run(self, sql, args=()):
        cursor = self.db.execute(sql, args)
        self.db.commit()
        return cursor


def no_install(python, libraries):
    raise AssertionError(f"nothing should be installed, asked for {libraries}")


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_keeps_contract_files_offers_raw_data_and_ignores_the_rest(self):
        result = clean_archive(make_zip(self.root / "s.zip", sales_files(manifest=False)), self.root / "pkg", self.root / "in")
        # The folder as it works on its author's machine, skills where coding agents keep them.
        self.assertEqual(result.kept, (".agents/skills/sales-review/SKILL.md", ".env.example", "AGENTS.md", "README.md",
                                       "sales/report.py", "tools/save_notes.py", "tools/summarise.py"))
        self.assertIn(LOCAL_SETTINGS, result.ignored)                 # .env never kept
        self.assertEqual(result.offered_inputs, ("raw/sales.csv",))
        self.assertIn(".venv/", result.ignored)
        self.assertIn("wiki/", result.ignored)
        self.assertIn("data/processed/", result.ignored)
        self.assertIn(MACOS_METADATA, result.ignored)
        self.assertEqual(skills_root(self.root / "pkg"), self.root / "pkg" / ".agents" / "skills")
        self.assertFalse((self.root / "pkg" / "wiki").exists())

    def test_rejects_unsafe_paths_and_links_in_kept_files(self):
        with self.assertRaises(UploadError):
            clean_archive(make_zip(self.root / "a.zip", {"../evil.py": "x"}), self.root / "p", self.root / "i")
        with self.assertRaises(UploadError):
            clean_archive(make_zip(self.root / "b.zip", {"tools/a.py": "x"}, links=("tools/link.py",)),
                          self.root / "p2", self.root / "i2")
        result = clean_archive(make_zip(self.root / "c.zip", {"tools/a.py": "x"}, links=(".venv/bin/python",)),
                               self.root / "p3", self.root / "i3")
        self.assertEqual(result.kept, ("tools/a.py",))

    def test_rejects_non_zip(self):
        bad = self.root / "x.zip"
        bad.write_text("not a zip")
        with self.assertRaises(UploadError):
            clean_archive(bad, self.root / "p", self.root / "i")

    def test_classify_data_folders(self):
        self.assertEqual(classify(PurePosixPath("data/raw/a.csv"))[0], "input")
        self.assertEqual(classify(PurePosixPath("data/outputs/a.csv"))[0], "ignore")
        self.assertEqual(classify(PurePosixPath("data/raw/notes.md"))[0], "ignore")
        self.assertEqual(classify(PurePosixPath("random.py"))[0], "keep")
        self.assertEqual(classify(PurePosixPath(".env.local"))[0], "ignore")
        self.assertEqual(classify(PurePosixPath("pkg.egg-info/PKG-INFO"))[0], "ignore")
        self.assertEqual(classify(PurePosixPath("tests/questions.yaml"))[0], "keep")


class DraftAndCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.pkg = root / "pkg"
        self.result = clean_archive(make_zip(root / "s.zip", sales_files(manifest=False)), self.pkg, root / "in")
        self.draft = draft_package(self.pkg, list(self.result.offered_inputs), "Sales Data", "ana")

    def tearDown(self):
        self.tmp.cleanup()

    def test_draft_maps_inputs_and_data_folder_and_leaves_out_wiki_tools(self):
        manifest = parse_manifest(self.draft.manifest)
        self.assertEqual(manifest.name, "sales-data")
        self.assertEqual(manifest.use_when, "Answer monthly sales questions by region.")
        self.assertEqual(manifest.commands, {"summarise": "python tools/summarise.py --raw {inputs.raw} --out {data}/processed"})
        self.assertEqual([i.name for i in manifest.inputs], ["raw"])
        self.assertTrue(any("save_notes.py keeps its own wiki" in note for note in self.draft.notes))
        self.assertEqual(self.draft.questions, ["Which region sold the most?"])

    def test_draft_detects_third_party_libraries(self):
        (self.pkg / "tools" / "extra.py").write_text("import pandas as pd\nimport yaml\npd.DataFrame().to_markdown()\n")
        draft = draft_package(self.pkg, list(self.result.offered_inputs), "s", "ana")
        self.assertEqual(draft.manifest["python"], ["pandas", "pyyaml", "tabulate"])

    def test_clean_package_passes(self):
        findings = check_package(self.pkg, parse_manifest(self.draft.manifest), uploaded=True)
        self.assertFalse(has_errors(findings))

    def test_a_plugin_that_changes_things_does_so_only_through_apply_commands(self):
        writes = {**self.draft.manifest, "writes": "bids", "proposals": ["bids"]}
        messages = " ".join(f.message for f in check_package(self.pkg, parse_manifest(writes), uploaded=True))
        self.assertIn("has no *-apply command", messages)                 # says it changes things, but how?
        applies = {**writes, "commands": {**writes["commands"], "bids-apply": writes["commands"]["summarise"]}}
        findings = check_package(self.pkg, parse_manifest(applies), uploaded=True)
        self.assertFalse(has_errors(findings), findings)                  # the Admin's approval is enough ...
        self.assertIn("only people with READ & WRITE", " ".join(f.message for f in findings))   # ... and is told
        hidden = {**self.draft.manifest, "commands": applies["commands"]}  # an apply command it does not declare
        self.assertIn("does not say what it changes", " ".join(
            f.message for f in check_package(self.pkg, parse_manifest(hidden), uploaded=True)))
        connection = parse_manifest({**self.draft.manifest, "connection": "google-ads-oauth"})
        self.assertIn("cannot declare a connection", " ".join(
            f.message for f in check_package(self.pkg, connection, uploaded=True)))

    def test_apply_commands_run_only_through_make_live(self):
        from kernel.runtime.make_live import makes_changes

        commands = {"brief": "python run.py brief", "bids-apply": "python -m apply bids", "x-apply": "python tools/push.py"}
        for command, args in (("bids-apply", []), ("python", ["-m", "apply", "bids"]), ("python", ["-m", "apply.main"]),
                              ("python", ["apply/__main__.py"]), ("python3", ["tools/push.py", "--now"])):
            with self.subTest(command=command, args=args):
                self.assertTrue(makes_changes(commands, command, args))
        for command, args in (("brief", []), ("python", ["run.py", "brief"]), ("python", ["-m", "applyx"])):
            with self.subTest(command=command, args=args):
                self.assertFalse(makes_changes(commands, command, args))

    def test_command_rules(self):
        for template in ("python tools/summarise.py; rm -rf /", "bash tools/summarise.py", "python ../outside.py",
                         "python tools/missing.py"):
            with self.subTest(template=template):
                manifest = parse_manifest({**self.draft.manifest, "commands": {"x": template}})
                self.assertTrue(has_errors(check_package(self.pkg, manifest, uploaded=True)))

    def test_bob_commands_only_for_engineered_packages_and_only_if_they_exist(self):
        manifest = parse_manifest({**self.draft.manifest, "commands": {"f": "bob fetch", "g": "bob nope"}})
        uploaded = [f.message for f in check_package(self.pkg, manifest, uploaded=True) if f.level == "error"]
        self.assertTrue(any("must look like: python tools" in m for m in uploaded))
        engineered = [f.message for f in check_package(self.pkg, manifest, uploaded=False, cli_commands={"fetch"})
                      if f.level == "error"]
        self.assertEqual(engineered, ["Command 'g' runs ./bob nope, which does not exist"])

    def test_skill_description_and_secrets(self):
        (self.pkg / ".agents" / "skills" / "sales-review" / "SKILL.md").write_text("no frontmatter\n")
        (self.pkg / "tools" / "config.py").write_text("refresh_token = '1//0abcdefghijklmnopqrstuvwxyz'\n")
        messages = [f.message for f in check_package(self.pkg, parse_manifest(self.draft.manifest), uploaded=True)
                    if f.level == "error"]
        self.assertTrue(any("needs a description" in m for m in messages))
        self.assertTrue(any("tools/config.py looks like it contains" in m for m in messages))

    def test_unused_input_is_a_warning(self):
        data = {**self.draft.manifest, "inputs": [{"name": "raw"}, {"name": "spare"}]}
        findings = check_package(self.pkg, parse_manifest(data), uploaded=True)
        self.assertIn("Input 'spare' is not used by any command", [f.message for f in findings])


class ManifestTests(unittest.TestCase):
    def test_reports_every_problem_in_plain_language(self):
        with self.assertRaises(ManifestError) as caught:
            parse_manifest({"name": "Bad Name", "version": 0, "commands": {"go": "python a.py {inputs.nope}"},
                            "python": "pandas", "colour": "blue"})
        problems = " | ".join(caught.exception.problems)
        for expected in ("unknown fields: colour", "name must be", "version must be", "use_when is required",
                         "{inputs.nope}", "python must be a list"):
            self.assertIn(expected, problems)

    def test_the_kernel_runs_only_contracts_it_speaks(self):
        base = {"name": "ok", "use_when": "x"}
        self.assertEqual(parse_manifest(base).contract, "ver_1.0")            # no field: written for ver_1.0
        self.assertEqual(parse_manifest({**base, "contract": "ver_1.0"}).to_dict()["contract"], "ver_1.0")
        for contract, expected in (("ver_2.0", "needs contract ver_2.0; this Bob speaks ver_1.1"),
                                   ("ver_1.9", "needs contract ver_1.9"), ("1.0", "must look like ver_1.0")):
            with self.subTest(contract=contract), self.assertRaises(ManifestError) as caught:
                parse_manifest({**base, "contract": contract})
            self.assertIn(expected, str(caught.exception))
        for path in sorted(Path("packages").glob("*/package.yaml")):          # every plugin says which it needs
            self.assertRegex(path.read_text(), r"\ncontract: ver_1\.[01]\n", path)

    def test_ver_1_1_plugins_pin_libraries_in_pyproject_and_describe_commands(self):
        from kernel.catalog.manifest import python_requirements

        raw = {"name": "ok", "use_when": "x", "contract": "ver_1.1", "python": "pyproject.toml", "commands": {
            "brief": "python run.py brief",
            "compare": {"run": "python run.py compare", "about": "Compare two periods",
                        "args": {"period": {"type": "text", "about": "e.g. last-week", "default": "last-week"},
                                 "by": {"type": "choice", "choices": ["campaign", "creative"], "about": "rows"}}}}}
        manifest = parse_manifest(raw)
        self.assertEqual(manifest.commands, {"brief": "python run.py brief", "compare": "python run.py compare"})
        self.assertEqual(manifest.command_info["compare"]["args"]["by"]["choices"], ["campaign", "creative"])
        self.assertEqual(parse_manifest(manifest.to_dict()).to_dict(), manifest.to_dict())   # round-trips
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "pyproject.toml").write_text('[project]\nname = "ok"\ndependencies = ["requests==2.32.3"]\n')
            self.assertEqual(python_requirements(manifest, Path(tmp)), ("requests==2.32.3",))
            with self.assertRaises(ManifestError):
                python_requirements(manifest, Path(tmp, "missing"))
        for broken, expected in (
                ({**raw, "contract": "ver_1.0"}, "need contract: ver_1.1"),
                ({**raw, "commands": {"c": {"run": "x", "args": {"n": {"type": "number", "about": "n", "default": "a"}}}}},
                 "the default must be a number"),
                ({**raw, "commands": {"c": {"run": "x", "args": {"n": {"type": "choice", "about": "n"}}}}},
                 "a choice lists its choices"),
                ({**raw, "commands": {"c": {"run": "x", "args": {"n": {"type": "text"}}}}}, "needs about"),
                ({**raw, "commands": {"c": {"about": "no run"}}}, "has nothing to run")):
            with self.subTest(expected=expected), self.assertRaises(ManifestError) as caught:
                parse_manifest(broken)
            self.assertIn(expected, str(caught.exception))

    def test_any_plugin_declares_client_settings_limits_and_its_resource_id(self):
        from kernel.catalog.settings import SettingsError, check_values
        manifest = parse_manifest({"name": "ok", "use_when": "x",
                                   "resource_id": {"label": "Account id", "pattern": "act_[0-9]+"},
                                   "client_settings": {"region": {"label": "Region", "type": "text", "pattern": "[a-z]{2}"}},
                                   "resource_settings": {"days": {"label": "Days", "type": "number", "min": 1, "max": 30}}})
        self.assertEqual(manifest.resource_id, {"label": "Account id", "pattern": "act_[0-9]+"})
        self.assertEqual(check_values(manifest.client_settings, {"region": "in"}), {"region": "in"})
        for specs, values in ((manifest.client_settings, {"region": "India"}), (manifest.resource_settings, {"days": 31}),
                              (manifest.resource_settings, {"days": 0})):
            with self.subTest(values=values), self.assertRaises(SettingsError):
                check_values(specs, values)
        for bad, expected in (({"resource_id": {"label": "x"}}, "resource_id needs a label and a pattern"),
                              ({"client_settings": {"a": {"label": "A", "type": "text", "min": 1}}}, "min must be a number"),
                              ({"client_settings": {"a": {"label": "A"}}, "resource_settings": {"a": {"label": "A"}}},
                               "either per resource or per client")):
            with self.subTest(bad=bad), self.assertRaises(ManifestError) as caught:
                parse_manifest({"name": "ok", "use_when": "x", **bad})
            self.assertIn(expected, str(caught.exception))

    def test_rejects_non_mapping_yaml_and_bad_yaml(self):
        for text in ("- a\n- b\n", "name: [unclosed"):
            with self.subTest(text=text), self.assertRaises(ManifestError):
                load_manifest_text(text)

    def test_a_skill_only_plugin_has_no_commands_inputs_or_libraries(self):
        self.assertEqual(parse_manifest({"name": "notes", "use_when": "x"}).commands, {})
        with self.assertRaises(ManifestError) as caught:
            parse_manifest({"name": "ok", "use_when": "x", "inputs": [{"name": "a"}, {"name": "a"}]})
        self.assertIn("cannot have inputs", str(caught.exception))
        self.assertIn("inputs are listed twice: a", str(caught.exception))


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = MiniStore()
        self.registry = PackageRegistry(self.store, self.root / "packages", installer=no_install)
        self.archive = make_zip(self.root / "sales.zip", sales_files())

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_folder_without_package_yaml_is_not_a_plugin_and_is_refused(self):
        from kernel.catalog.upload import UploadError

        bare = make_zip(self.root / "bare.zip", sales_files(manifest=False))
        with self.assertRaisesRegex(UploadError, "not a Bob plugin: it has no package.yaml"):
            self.registry.upload(bare, "sales", "admin", "admin")
        self.assertEqual(list((self.root / "packages").glob("*/package")), [])   # nothing kept

    def test_upload_test_publish(self):
        record = self.registry.upload(self.archive, "sales", "admin", "admin")
        self.assertEqual((record.status, record.version), ("draft", 1))
        self.assertIn("package.yaml came with the upload", record.notes[0])
        tested = self.registry.test(record.id)
        self.assertEqual(tested.status, "tested", tested.test)
        self.assertIn("total=12 top=2 leaked=[]", tested.test["results"][0]["output"])
        self.assertEqual(tested.environment["python"], sys.executable)
        live = self.registry.publish(record.id)
        self.assertEqual(live.status, "live")
        self.assertTrue((self.registry.home(record.id) / "manifest.yaml").exists())
        with self.assertRaises(LifecycleError):
            self.registry.save_manifest(record.id, live.manifest_yaml, [])
        second = self.registry.upload(self.archive, "sales", "admin", "admin")
        self.assertEqual(second.version, 2)

    def test_a_folder_that_works_on_a_laptop_is_checked_with_its_own_tests(self):
        files = {
            "irf/package.yaml": "name: irf-analyst\nuse_when: IRF questions.\nresources: false\n"
                                "secrets:\n  IRF_READER_DSN: {label: Read-only database URL, get_from: your database admin}\n"
                                "test: python -m unittest discover -s tests\n",
            "irf/.agents/skills/irf/SKILL.md": "---\nname: irf\ndescription: IRF questions.\n---\nRun python -m irfcli.\n",
            "irf/irfcli/__init__.py": "",
            "irf/irfcli/__main__.py": "import os\nprint('rows', os.environ.get('IRF_READER_DSN', 'none'))\n",
            "irf/tests/test_cli.py": "import unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n"
                                     "        import irfcli\n",
            "irf/.env": "IRF_READER_DSN=postgres://real-secret\n"}
        record = self.registry.upload(make_zip(self.root / "irf.zip", files), "irf", "ana", "ana")
        self.assertFalse((self.registry.package_dir(record.id) / ".env").exists())
        tested = self.registry.test(record.id)
        self.assertEqual(tested.status, "tested", tested.test)
        self.assertEqual(tested.test["results"][0]["command"], "python -m unittest discover -s tests")
        self.assertIn("Ran 1 test", tested.test["results"][0]["error"])

    def test_a_password_pasted_into_package_yaml_is_refused(self):
        record = self.registry.upload(self.archive, "sales", "admin", "admin")
        pasted = record.manifest_yaml + "secrets:\n  DB_URL='postgresql://reader:S3cretPassw0rd@ep-lake-123.neon.tech:5432/x'\n"
        with self.assertRaises(LifecycleError) as caught:
            self.registry.save_manifest(record.id, pasted, [])
        self.assertIn("paste its value on the client's CONNECTION form", str(caught.exception))
        self.assertNotIn("S3cretPassw0rd", self.registry.get(record.id).manifest_yaml)
        example = (record.manifest_yaml + "# e.g. postgresql://reader:<password>@host/db\n"
                   "# test: postgresql://reader:PRIVATE_dsn_marker@host.invalid/db\n")
        self.registry.save_manifest(record.id, example, [])                 # a placeholder is fine

    def test_failing_command_stays_draft_and_untested_cannot_go_live(self):
        record = self.registry.upload(self.archive, "sales", "admin", "admin")
        broken = record.manifest_yaml.replace("--out {data}/processed", "--out {data}/processed --top notanumber")
        self.registry.save_manifest(record.id, broken, ["q"])
        result = self.registry.test(record.id)
        self.assertEqual(result.status, "draft")
        self.assertFalse(result.test["passed"])
        with self.assertRaises(LifecycleError):
            self.registry.publish(record.id)

    def test_errors_block_testing_and_unknown_packages_are_refused(self):
        record = self.registry.upload(self.archive, "sales", "admin", "admin")
        self.registry.save_manifest(record.id, record.manifest_yaml.replace("python tools", "bash tools"), [])
        with self.assertRaises(LifecycleError):
            self.registry.test(record.id)
        with self.assertRaises(LifecycleError):
            self.registry.get("no-such-package")

    def test_package_yaml_from_upload_is_kept(self):
        files = sales_files()
        files["sales/package.yaml"] = textwrap.dedent("""\
            name: sales
            use_when: Sales by region.
            inputs:
              - name: raw
            commands:
              summarise: python tools/summarise.py --raw {inputs.raw} --out {data}/processed
            """)
        record = self.registry.upload(make_zip(self.root / "with.zip", files), "x", "admin", "admin")
        self.assertEqual(record.notes[0], "package.yaml came with the upload")
        self.assertEqual(record.manifest().use_when, "Sales by region.")


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.pkg = root / "pkg"
        result = clean_archive(make_zip(root / "s.zip", sales_files()), self.pkg, root / "offered")
        self.manifest = parse_manifest(draft_package(self.pkg, list(result.offered_inputs), "sales", "a").manifest)
        self.resource = ResourcePaths(root / "resource")
        (self.resource.inputs / "raw").mkdir(parents=True)
        (self.resource.inputs / "raw" / "march.csv").write_text("region,units\nnorth,1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_fills_inputs_data_and_options(self):
        argv = build_argv(self.manifest, "summarise", self.resource, "/py", ["--top", "3"])
        self.assertEqual(argv, ["/py", "tools/summarise.py", "--raw", str(self.resource.inputs / "raw" / "march.csv"),
                                "--out", f"{self.resource.data}/processed", "--top", "3"])

    def test_unknown_command_and_missing_input(self):
        with self.assertRaises(RunError):
            build_argv(self.manifest, "nope", self.resource, "/py", [])
        empty = ResourcePaths(Path(self.tmp.name) / "empty")
        with self.assertRaises(RunError):
            build_argv(self.manifest, "summarise", empty, "/py", [])

    def test_script_gets_no_secrets_and_the_run_is_logged(self):
        with patch.dict(os.environ, {"GOOGLE_TOKEN": "x", "CLIENT_SECRET": "y"}):
            result = run_command(self.manifest, self.pkg, self.resource, "summarise", python=sys.executable)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("leaked=[]", result.stdout)
        self.assertTrue((self.resource.data / "processed" / "total.json").exists())
        log = json.loads(self.resource.run_log.read_text().splitlines()[-1])
        self.assertEqual((log["package"], log["command"], log["exit_code"]), ("sales", "summarise", 0))


class SandboxMountTests(unittest.TestCase):
    """A plugin that takes no uploads (Meta Ads, Creative Studio) has a resource with no inputs folder; the
    sandbox mounts that folder, and bwrap refuses to start when a mounted folder is missing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.pkg = root / "pkg"
        (self.pkg / "tools").mkdir(parents=True)
        (self.pkg / "tools" / "hello.py").write_text("print('hello from the sandbox')\n")
        self.manifest = load_manifest_text(textwrap.dedent("""\
            name: hello
            version: 1
            owner: test
            use_when: Says hello; takes no uploads.
            commands:
              hello: python tools/hello.py
            """))
        self.resource = ResourcePaths(root / "resource")          # brand new: no inputs, no data

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_folder_the_sandbox_mounts_exists_when_the_run_starts(self):
        seen = {}

        def fake_run(argv, **_):
            sources = [argv[i + 1] for i, a in enumerate(argv) if a in ("--bind", "--ro-bind")]
            seen["missing"] = [s for s in sources if not Path(s).exists()]
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch("kernel.runtime.run.subprocess.run", fake_run):
            run_command(self.manifest, self.pkg, self.resource, "hello", python=sys.executable, sandbox="bwrap")
        self.assertEqual(seen["missing"], [])

    @unittest.skipUnless(shutil.which("bwrap"), "bwrap is not installed here (it is in Bob's container)")
    def test_a_plugin_with_no_inputs_runs_in_the_real_sandbox(self):
        result = run_command(self.manifest, self.pkg, self.resource, "hello", python=sys.executable, sandbox="bwrap")
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("hello from the sandbox", result.stdout)


class ResourceAccessTests(unittest.TestCase):
    def setUp(self):
        self.store = MiniStore()
        res.enable_package(self.store, "c1", "sales", "admin")
        self.resource = res.create_resource(self.store, "c1", "sales", " Sales  North ", "admin")

    def test_names_are_cleaned_and_unique(self):
        self.assertEqual(self.resource.name, "Sales North")
        with self.assertRaises(ValueError):
            res.create_resource(self.store, "c1", "sales", "Sales North", "admin")
        with self.assertRaises(ValueError):
            res.create_resource(self.store, "c1", "sales", "  ", "admin")

    def test_members_need_a_grant_and_admins_see_everything(self):
        with self.assertRaises(res.AccessError):
            res.resource_permission(self.store, "ana", "member", self.resource)
        self.assertEqual(res.permitted_resources(self.store, "ana", "member", "c1"), [])
        self.assertEqual(res.resource_permission(self.store, "admin", "admin", self.resource), "read_write")
        res.grant(self.store, self.resource, "ana", "read", "admin")
        self.assertEqual(res.resource_permission(self.store, "ana", "member", self.resource), "read")
        self.assertEqual([r.id for r in res.permitted_resources(self.store, "ana", "member", "c1")], [self.resource.id])
        res.revoke(self.store, self.resource, "ana")
        with self.assertRaises(res.AccessError):
            res.resource_permission(self.store, "ana", "member", self.resource)

    def test_switching_a_package_off_hides_its_resources_but_keeps_them(self):
        res.grant(self.store, self.resource, "ana", "read", "admin")
        res.disable_package(self.store, "c1", "sales")
        self.assertEqual(res.permitted_resources(self.store, "ana", "member", "c1"), [])
        self.assertEqual(res.permitted_resources(self.store, "admin", "admin", "c1"), [])
        self.assertEqual([r.id for r in res.list_resources(self.store, "c1")], [self.resource.id])
        res.enable_package(self.store, "c1", "sales", "admin")
        self.assertEqual(res.enabled_packages(self.store, "c1"), {"sales"})
        self.assertEqual(len(res.permitted_resources(self.store, "ana", "member", "c1")), 1)

    def test_grants_only_to_members_with_valid_permissions(self):
        with self.assertRaises(res.AccessError):
            res.grant(self.store, self.resource, "bo", "read", "admin")
        with self.assertRaises(ValueError):
            res.grant(self.store, self.resource, "ana", "owner", "admin")

    def test_inactive_resource_and_other_clients(self):
        res.grant(self.store, self.resource, "ana", "read", "admin")
        self.store.run("UPDATE resources SET is_active=0 WHERE id=?", (self.resource.id,))
        inactive = res.get_resource(self.store, "c1", self.resource.id)
        with self.assertRaises(res.AccessError):
            res.resource_permission(self.store, "admin", "admin", inactive)
        with self.assertRaises(res.AccessError):
            res.get_resource(self.store, "c2", self.resource.id)

    def test_settings_goals_external_ids_and_scheduler_access(self):
        account = res.create_resource(self.store, "c1", "google-ads", "Demand", "admin", external_id="1112223333",
                                      settings={"currency": "INR"})
        self.assertEqual((account.external_id, account.settings), ("1112223333", {"currency": "INR"}))
        with self.assertRaises(ValueError):
            res.create_resource(self.store, "c1", "google-ads", "Other", "admin", external_id="1112223333")
        res.create_resource(self.store, "c2", "google-ads", "Demand", "admin", external_id="1112223333")
        updated = res.update_resource(self.store, account, goals={"objective": "grow"}, is_active=False)
        self.assertEqual((updated.goals, updated.is_active, updated.settings), ({"objective": "grow"}, False, {"currency": "INR"}))
        res.grant(self.store, self.resource, "ana", "read_write", "admin")
        # Scheduling is the Scheduler plugin's: switched on for the client, then Admins and ticked users.
        self.assertFalse(res.may_schedule(self.store, "ana", "admin", "c1"))
        res.enable_package(self.store, "c1", res.SCHEDULER, "admin")
        self.assertEqual((res.may_schedule(self.store, "x", "admin", "c1"), res.may_schedule(self.store, "ana", "member", "c1")),
                         (True, False))
        res.set_plugin_user(self.store, "c1", res.SCHEDULER, "ana", True, "admin")
        self.assertTrue(res.may_schedule(self.store, "ana", "member", "c1"))
        self.assertEqual([g.permission for g in res.client_grants(self.store, "c1")], ["read_write"])
        res.revoke_all(self.store, "c1", "ana")
        self.assertEqual(res.client_grants(self.store, "c1"), [])


def skill(root: Path, name: str, description: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\nbody\n")


class WorkspaceTests(unittest.TestCase):
    def build(self, root: Path, packages):
        kernel_skills = root / "kernel-skills"
        if not kernel_skills.exists():
            skill(kernel_skills, "bob-scheduling", "Schedule jobs.")
        app_root = root / "app"
        app_root.mkdir(exist_ok=True)
        (app_root / "SOUL.md").write_text("voice")
        (app_root / "bob").write_text("#!/bin/sh\n")
        return prepare_workspace(root / "conv" / "workspace", packages, app_root, kernel_skills)

    def test_one_workspace_holds_every_package_in_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_archive(make_zip(root / "s.zip", sales_files()), root / "pkg", root / "in")
            ads = root / "ads"
            skill(ads / "skills", "ads-analysis", "Ad performance.")
            skill(ads / "skills", "ads-onboarding", "Local setup.")
            (ads / "AGENTS.md").write_text("# Ads rules\n\nUse ./bob brief.\n")
            packages = [
                ScopePackage("ads", "Ad spend and installs.", ads,
                             (ScopeResource("Demand", "1112223333", "read_write", True),), frozenset({"ads-onboarding"})),
                ScopePackage("sales", "Sales by region.", root / "pkg",
                             (ScopeResource("Sales North", "sales-north", "read"),
                              ScopeResource("Sales South", "sales-south", "read"))),
            ]
            workspace = self.build(root, packages)
            for harness in (".agents", ".claude"):
                index = (workspace / harness / "skills" / "INDEX.md").read_text()
                for name in ("sales-review", "ads-analysis", "bob-scheduling"):
                    self.assertIn(name, index)
                self.assertNotIn("ads-onboarding", index)
            agents = (workspace / "AGENTS.md").read_text()
            self.assertIn("You are Bob, a marketing analyst", agents)
            self.assertIn("### Plugin `ads` (commands: the `bob_plugin_run` tool, plugin `ads`, or `./bob <command>`)", agents)
            self.assertIn("### Plugin `sales` (commands: the `bob_plugin_run` tool, plugin `sales`, or `./bob <command>`)", agents)
            self.assertIn("Demand: wiki folder `wiki/1112223333/`, permission read_write — **focus of this chat**", agents)
            self.assertIn('--resource "<name>"', agents)
            self.assertIn("## Rules of plugin `ads`", agents)
            self.assertIn("### Sales guide", agents)
            self.assertTrue(os.access(workspace / "bob", os.X_OK))

    def test_old_google_leftovers_are_removed_from_every_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_archive(make_zip(root / "s.zip", sales_files()), root / "pkg", root / "in")
            for leftover in ("data", ".bob", "garf"):
                (root / "conv" / "workspace" / leftover).mkdir(parents=True)
            sales = ScopePackage("sales", "Sales.", root / "pkg", (ScopeResource("N", "n", "read"),))
            workspace = self.build(root, [sales])
            for leftover in ("data", ".bob", "garf"):
                self.assertFalse((workspace / leftover).exists())


class RunCommandScopeTests(unittest.TestCase):
    def test_bob_run_picks_the_named_resource_and_asks_when_ambiguous(self):
        import argparse
        from kernel.runtime.cli import run_package_command

        def call(*args, command="summarise"):
            return run_package_command(argparse.Namespace(list=False, package_name="sales", package_command=command,
                                                          args=list(args)))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MiniStore()
            registry = PackageRegistry(store, root / "packages", installer=no_install)
            record = registry.upload(make_zip(root / "s.zip", sales_files()), "sales", "admin", "ops")
            record = registry.publish(registry.test(record.id).id)
            north, south = root / "north", root / "south"
            for folder, rows in ((north, "north,5\n"), (south, "south,9\n")):
                (folder / "inputs" / "raw").mkdir(parents=True)
                (folder / "inputs" / "raw" / "sales.csv").write_text("region,units\n" + rows)
            packages = {"sales": {"home": str(registry.home(record.id)), "python": sys.executable,
                                  "resources": {"Sales North": str(north), "Sales South": str(south)}}}
            path = root / "packages.json"
            path.write_text(json.dumps(packages))
            import contextlib
            import io
            with patch.dict(os.environ, {"BOB_PACKAGES_FILE": str(path), "BOB_PACKAGE_SANDBOX": "process"}), \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(call(), 2)  # two resources: Bob must name one
                self.assertEqual(call("--resource", "Sales South"), 0)
                self.assertTrue(list((south / "data").rglob("*")))
                self.assertFalse((north / "data").exists())
                self.assertEqual(run_package_command(argparse.Namespace(list=False, package_name="other",
                                                                        package_command="x", args=[])), 2)


class GatewayPackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {
            "BOB_METADATA_DB": str(base / "metadata.sqlite3"), "BOB_STATE_ROOT": str(base / "state"),
            "BOB_SECRET_ROOT": str(base / "secrets"), "ADMIN_BOOTSTRAP_SECRET": "test-bootstrap",
            "ADMIN_IDENTIFIER": "", "ADMIN_PASSWORD": "", "BOB_PACKAGE_SANDBOX": "process"}, clear=False)
        self.env.start()
        from fastapi.testclient import TestClient
        from server.app import app
        from tests.test_hosted_gateway import FakeRunner
        self.app = app
        self.client = TestClient(app)
        self.client.__enter__()
        self.app.state.runner = FakeRunner()
        self.archive = make_zip(base / "sales.zip", sales_files())

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def admin(self):
        r = self.client.post("/auth/bootstrap", json={"secret": "test-bootstrap", "identifier": "admin",
                                                       "password": "a-secure-password", "client_name": "Test Client"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["csrf"], self.app.state.store.one("SELECT id FROM client_instances")["id"]

    def _chat(self, headers, text="Hello"):
        conversation = self.client.post("/api/conversations", headers=headers).json()["id"]
        sent = self.client.post(f"/api/conversations/{conversation}/messages", headers=headers,
                                json={"content": text}).json()
        for _ in range(200):
            if self.client.get(f"/api/jobs/{sent['job_id']}").json()["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        return self.app.state.runner.calls[-1]

    def _member(self, base, h, email, password):
        self.client.post(f"{base}/users", headers=h, json={"identifier": email, "password": password})
        self.app.state.store.run("UPDATE users SET password_must_change=0")

    def _login(self, email, password):
        return {"X-CSRF-Token": self.client.post("/auth/login", json={"identifier": email, "password": password}).json()["csrf"]}

    def test_the_admin_renames_a_plugin_for_people_and_its_id_stays(self):
        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        self.client.put(f"{base}/packages/scheduler/enabled", headers=h, json={"enabled": True})
        renamed = self.client.put("/api/admin/plugins/scheduler/label", headers=h, json={"label": "  JTBD "})
        self.assertEqual(renamed.json(), {"name": "scheduler", "label": "JTBD"}, renamed.text)
        for taken in ("plugin-builder", "jtbd"):     # another plugin's id or shown name
            self.assertEqual(self.client.put("/api/admin/plugins/creative-studio/label", headers=h,
                                             json={"label": taken}).status_code, 400)
        self.assertEqual(self.client.put("/api/admin/plugins/nope/label", headers=h, json={"label": "X"}).status_code, 404)
        listed = {p["name"]: p["label"] for p in self.client.get("/api/admin/packages", headers=h).json()}
        self.assertEqual((listed["scheduler"], listed["plugin-builder"]), ("JTBD", "plugin-builder"))
        offered = {p["name"]: p["label"] for p in self.client.get(f"{base}/packages", headers=h).json()}
        self.assertEqual(offered["scheduler"], "JTBD")
        self.assertEqual({p["name"]: p["label"] for p in self.client.get("/api/packages").json()}["scheduler"], "JTBD")
        agents = (Path(self._chat(h)["workspace"]) / "AGENTS.md").read_text()
        self.assertIn("### Plugin JTBD (id `scheduler`)", agents)
        self.assertIn("People call it JTBD", agents)
        # Back to its id.
        self.client.put("/api/admin/plugins/scheduler/label", headers=h, json={"label": ""})
        listed = {p["name"]: p["label"] for p in self.client.get("/api/admin/packages", headers=h).json()}
        self.assertEqual(listed["scheduler"], "scheduler")

    def test_anyone_builds_a_personal_plugin_in_chat_and_the_admin_shares_it(self):
        from kernel.catalog.submit import submit_folder

        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        self.client.put(f"{base}/packages/plugin-builder/enabled", headers=h, json={"enabled": True})
        self._member(base, h, "bo@example.com", "bo-password-12")
        self._member(base, h, "ana@example.com", "ana-password-1")
        users = {u["email_or_identifier"]: u["id"] for u in self.client.get(base, headers=h).json()["users"]}
        detail = self.client.get(base, headers=h).json()
        self.assertEqual(detail["plugin_access"][0]["name"], "plugin-builder")   # off for everyone until ticked
        ana = self._login("ana@example.com", "ana-password-1")
        self.assertNotIn("plugin-builder", self._chat(ana)["environment"]["BOB_SCOPE_PACKAGES"])
        self.assertEqual({p["name"]: p["state"] for p in self.client.get("/api/packages").json()}["plugin-builder"],
                         "no_access")
        h = self._login("admin", "a-secure-password")
        ticked = self.client.put(f"{base}/packages/plugin-builder/users/{users['ana@example.com']}", headers=h,
                                 json={"allowed": True})
        self.assertEqual(ticked.json()["users"], [users["ana@example.com"]], ticked.text)
        ana = self._login("ana@example.com", "ana-password-1")
        call = self._chat(ana, "I want to make a plugin for funnel reports")
        self.assertIn("plugin-builder", call["environment"]["BOB_SCOPE_PACKAGES"])
        self.assertTrue((Path(call["workspace"]) / ".agents" / "skills" / "plugin-builder" / "SKILL.md").exists())
        # What Bob writes in the workspace with the Plugin Builder skill.
        folder = Path(call["workspace"]) / "plugins" / "funnel"
        files = {
            "package.yaml": "name: funnel\nuse_when: Funnel report questions.\ninputs:\n  - name: report\n"
                            "    description: funnel export\ncommands:\n  rows: python tools/rows.py --input {inputs.report}\n",
            "tools/rows.py": "import argparse, csv\np = argparse.ArgumentParser(); p.add_argument('--input', action='append')\n"
                             "rows = list(csv.DictReader(open(p.parse_args().input[-1])))\nprint(f'{len(rows)} rows')\n",
            "skills/funnel/SKILL.md": "---\nname: funnel\ndescription: Funnel report questions.\n---\n\nRun rows.\n",
            "data/report/report.csv": "stage,users\nvisit,10\nsignup,3\n",
            "tests/questions.yaml": "questions:\n  - How many stages?\n"}
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        env = {**call["environment"], "BOB_PACKAGE_SANDBOX": "process"}
        broken = folder.parent / "broken"
        broken.mkdir()
        (broken / "package.yaml").write_text("name: broken\nuse_when: x\ncommands:\n  go: python tools/go.py\n")
        (broken / "tools").mkdir()
        (broken / "tools" / "go.py").write_text("raise SystemExit('no data')\n")
        (broken / "skills" / "b").mkdir(parents=True)
        (broken / "skills" / "b" / "SKILL.md").write_text("---\nname: b\ndescription: b\n---\nb\n")
        failed = submit_folder("plugins/broken", env)
        self.assertFalse(failed["submitted"])
        self.assertIn("go failed", failed["problems"][0])
        self.assertFalse(self.app.state.store.one("SELECT 1 FROM packages WHERE name='broken'"))   # nothing left behind
        self.assertFalse(submit_folder("../../etc", env)["submitted"])
        done = submit_folder("plugins/funnel", env, source="https://github.com/example/funnel@abc123")
        self.assertTrue(done["submitted"], done)
        self.assertEqual(done["questions"], ["How many stages?"])
        self.assertEqual(self.app.state.store.one("SELECT files_json FROM packages WHERE name='funnel'")[0].count(
            "https://github.com/example/funnel@abc123"), 1)

        # Ana's next chat has it, personal: on its sample data, no internet or keys; Bo's does not.
        call = self._chat(ana, "How many stages?")
        agents = (Path(call["workspace"]) / "AGENTS.md").read_text()
        self.assertIn("### Plugin `funnel`", agents)
        self.assertIn("Personal: this user built it", agents)
        self.assertIn("call `bob_plugin_run` with plugin `funnel` and command `python ...`", agents)            # code runs through Bob
        self.assertIn("ignore those steps", agents)                          # its laptop setup does not apply
        entry = json.loads(Path(call["environment"]["BOB_PACKAGES_FILE"]).read_text())["funnel"]
        self.assertTrue(entry["personal"])
        out = io.StringIO()
        newer = Path(call["workspace"]) / "newer.csv"
        newer.write_text("stage,users\na,1\nb,1\nc,1\nd,1\n")
        with patch.dict(os.environ, {**call["environment"], "BOB_PACKAGE_SANDBOX": "process"}), redirect_stdout(out), \
                patch("os.getcwd", return_value=call["workspace"]):
            from kernel.runtime import cli
            import argparse
            self.assertEqual(cli.run_package_command(argparse.Namespace(package_name="funnel", package_command="rows",
                                                                        list=False, args=[])), 0)
            self.assertEqual(cli.run_package_command(argparse.Namespace(package_name="funnel", package_command="rows",
                                                                        list=False, args=["--input", str(newer)])), 0)
        self.assertEqual(out.getvalue().split(), ["2", "rows", "4", "rows"])
        bo = self._login("bo@example.com", "bo-password-12")
        bo_call = self._chat(bo)
        self.assertNotIn("### Plugin `funnel`", (Path(bo_call["workspace"]) / "AGENTS.md").read_text())
        self.assertNotIn("plugin-builder", bo_call["environment"]["BOB_SCOPE_PACKAGES"])   # not ticked

        # The Admin sees who built it and makes it available to the client.
        h = self._login("admin", "a-secure-password")
        listed = {p["name"]: p for p in self.client.get("/api/admin/packages", headers=h).json()}
        self.assertEqual((listed["funnel"]["status"], listed["funnel"]["personal"]["author"]), ("personal", "ana@example.com"))
        # Before sharing, the Admin adds the key and site it may use: it stays personal, and Ana's runs carry on
        # without them (the plugin falls back to its files).
        funnel_id = listed["funnel"]["id"]
        yaml_text = listed["funnel"]["manifest_yaml"] + "secrets:\n  api_key: Funnel API key\nnetwork: [api.example.com]\n"
        saved = self.client.put(f"/api/admin/packages/{funnel_id}", headers=h,
                                json={"manifest_yaml": yaml_text, "questions": ["How many stages?"]})
        self.assertEqual(saved.json()["status"], "personal", saved.text)
        ana = self._login("ana@example.com", "ana-password-1")
        call = self._chat(ana, "How many stages?")
        out = io.StringIO()
        with patch.dict(os.environ, {**call["environment"], "BOB_PACKAGE_SANDBOX": "process"}), redirect_stdout(out):
            self.assertEqual(cli.run_package_command(argparse.Namespace(package_name="funnel", package_command="rows",
                                                                        list=False, args=[])), 0)
        self.assertEqual(out.getvalue().split(), ["2", "rows"])
        h = self._login("admin", "a-secure-password")
        todo = self.client.get(f"/api/admin/packages/{funnel_id}", headers=h).json()["setup"]
        self.assertEqual([(step["label"].split(" ")[0], step["done"]) for step in todo],
                         [("Check", True), ("Run", True), ("Approve", False), ("Paste", False)])
        self.assertEqual(todo[0]["label"], "Check the sites it connects to: api.example.com")
        self.assertIn("only names them; the values go there", todo[3]["hint"])
        shared = self.client.post(f"/api/admin/packages/{funnel_id}/share", headers=h)
        self.assertEqual(shared.json()["status"], "live", shared.text)
        offered = {p["name"]: p for p in self.client.get(f"{base}/packages", headers=h).json()}
        self.assertTrue(offered["funnel"]["enabled"])
        self.assertEqual(offered["funnel"]["secrets"], {"api_key": "Funnel API key"})   # its CONNECTION form

        # Version 2 takes its files from chat (no resource) and keeps the Admin's key and site; it comes with
        # Bob's review, and the Admin sees which files changed since the approved version.
        (folder / "package.yaml").write_text(
            "name: funnel\nuse_when: Funnel report questions.\nresources: false\n"
            "commands:\n  rows: python tools/rows.py --input tests/samples/report.csv\n")
        (folder / "tests" / "samples").mkdir()
        (folder / "tests" / "samples" / "report.csv").write_text("stage,users\nvisit,10\n")
        done = submit_folder("plugins/funnel", env, review="**What it does:** counts funnel rows.\n"
                                                          "**Connects to:** nothing.")
        self.assertTrue(done["submitted"], done)
        v2 = next(p for p in self.client.get("/api/admin/packages", headers=h).json()
                  if p["name"] == "funnel" and p["version"] == done["version"])
        manifest = yaml.safe_load(v2["manifest_yaml"])
        self.assertEqual((manifest["secrets"], manifest["network"], manifest["resources"]),
                         ({"api_key": "Funnel API key"}, ["api.example.com"], False))
        self.assertIn("Kept from live v1, set by the Admin: secrets, network", v2["notes"])
        self.assertTrue(v2["review"].startswith("**What it does:** counts funnel rows."))
        self.assertEqual((v2["changes"]["changed"], "tests/samples/report.csv" in v2["changes"]["added"]),
                         (["package.yaml"], True))
        # Ana has no data for the live v1, so her chats have the waiting v2 (on its sample, no keys). Someone with
        # the live plugin in their chat keeps it, with its keys, until the update is approved.
        ana = self._login("ana@example.com", "ana-password-1")
        call = self._chat(ana, "How many stages?")
        out = io.StringIO()
        with patch.dict(os.environ, {**call["environment"], "BOB_PACKAGE_SANDBOX": "process"}), redirect_stdout(out), \
                patch("os.getcwd", return_value=call["workspace"]):
            newer = Path(call["workspace"]) / "newer.csv"
            newer.write_text("stage,users\na,1\nb,1\nc,1\n")
            for extra in ([], ["--input", str(newer)]):
                self.assertEqual(cli.run_package_command(argparse.Namespace(
                    package_name="funnel", package_command="rows", list=False, args=extra)), 0)
        self.assertEqual(out.getvalue().split(), ["1", "rows", "3", "rows"])   # its sample, then the chat file
        from server import app as server_app
        from server.package_chat import _add_personal
        from kernel.runtime.workspace import ScopePackage
        live = ScopePackage("funnel", "Funnel report questions.", Path("live"), ())
        packages, uploaded = [live], {}
        _add_personal(self.app.state.store, users["ana@example.com"], client_id, server_app.STATE_ROOT,
                      packages, uploaded)
        self.assertEqual((packages, uploaded), ([live], {}))
        h = self._login("admin", "a-secure-password")
        copies = self.client.get("/api/admin/packages", headers=h).json()
        self.assertEqual([p["version"] for p in copies if p["name"] == "funnel"], [done["version"], 1])   # newest first

        # Approving the update replaces the live plugin: one plugin per name.
        h = self._login("admin", "a-secure-password")
        approved = self.client.post(f"/api/admin/packages/{v2['id']}/share", headers=h)
        self.assertEqual(approved.json()["status"], "live", approved.text)
        copies = self.app.state.store.all("SELECT id, status FROM packages WHERE name='funnel'")
        self.assertEqual([tuple(row) for row in copies], [(v2["id"], "live")])
        self.client.put(f"{base}/packages/funnel/connection", headers=h, json={"secrets": {"api_key": "k-1"}})

        # Deleting it removes it everywhere, after showing what goes.
        exported = self.client.get(f"/api/admin/packages/{v2['id']}/export", headers=h)
        self.assertEqual(exported.headers["content-type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(exported.content)) as bundle:
            names = set(bundle.namelist())
            self.assertIn("funnel/tools/rows.py", names)
            self.assertIn("secrets:", bundle.read("funnel/package.yaml").decode())   # the label as Bob runs it
            self.assertNotIn("k-1", "".join(bundle.read(n).decode(errors="ignore") for n in names))   # never keys
        ref = json.loads(self.app.state.store.one("SELECT secrets_json FROM connections WHERE package_name='funnel'")[0])["api_key"]
        preview = self.client.get(f"/api/admin/packages/{v2['id']}/delete", headers=h).json()
        self.assertEqual((preview["copies"], preview["connected_clients"]), (1, 1))
        self.assertEqual(len(preview["clients"]), 1)
        deleted = self.client.delete(f"/api/admin/packages/{v2['id']}", headers=h)
        self.assertEqual(deleted.json()["deleted"], "funnel", deleted.text)
        store = self.app.state.store
        for table in ("packages WHERE name", "client_packages WHERE package_name", "connections WHERE package_name"):
            self.assertIsNone(store.one(f"SELECT 1 FROM {table}='funnel'"), table)
        self.assertFalse((self.app.state.secrets.root / ref.split(":", 1)[1]).exists())   # its key is gone too
        refused = self.client.delete(f"/api/admin/packages/{listed['plugin-builder']['id']}", headers=h)
        self.assertEqual(refused.status_code, 400)                          # built-ins are switched off, not deleted

    def test_a_plugin_needing_a_new_library_waits_for_the_admin(self):
        from kernel.catalog.submit import submit_folder

        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        call = self._chat(h)
        folder = Path(call["workspace"]) / "plugins" / "stats"
        for name, text in {"package.yaml": "name: stats\nuse_when: Stats.\npython: [\"statsmodels>=0.14\"]\nresources: false\n",
                           "skills/stats/SKILL.md": "---\nname: stats\ndescription: Stats.\n---\nx\n"}.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        done = submit_folder("plugins/stats", {**call["environment"], "BOB_PACKAGE_SANDBOX": "process"})
        self.assertEqual((done["submitted"], done["waiting_for_admin"]), (True, ["statsmodels>=0.14"]))
        listed = {p["name"]: p for p in self.client.get("/api/admin/packages", headers=h).json()}
        self.assertEqual(listed["stats"]["setup"][0]["label"], "Approve statsmodels>=0.14 under APPROVED LIBRARIES at the bottom of this page")
        self.assertEqual(listed["stats"]["personal"]["client_id"], client_id)     # it knows which client it is for

    def test_a_review_with_a_credential_in_it_is_dropped(self):
        from kernel.catalog.submit import submit_folder

        csrf, _client = self.admin()
        h = {"X-CSRF-Token": csrf}
        call = self._chat(h)
        folder = Path(call["workspace"]) / "plugins" / "notes"
        for name, text in {"package.yaml": "name: notes\nuse_when: Notes.\nresources: false\n",
                           "skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes.\n---\nx\n"}.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        done = submit_folder("plugins/notes", {**call["environment"], "BOB_PACKAGE_SANDBOX": "process"},
                             review="Connects to postgresql://reader:Hunter2Secret@ep-x.neon.tech/db")
        self.assertTrue(done["submitted"], done)
        listed = {p["name"]: p for p in self.client.get("/api/admin/packages", headers=h).json()}
        self.assertEqual((listed["notes"]["review"], listed["notes"]["changes"]), ("", None))

    def test_an_install_keeps_every_pin_the_plugin_declares(self):
        from kernel.catalog import deps

        seen = {}

        def run(command, **_):
            constraint = command[command.index("--constraint") + 1]
            seen["command"], seen["pins"] = command, Path(constraint).read_text().split()
        with patch.object(deps.subprocess, "run", side_effect=run):
            deps._uv_install(Path("/env/bin/python"), ["newlib==1.0"], ["newlib==1.0", "pyyaml==6.0.3"])
        self.assertEqual(seen["pins"], ["newlib==1.0", "pyyaml==6.0.3"])     # Bob's own pyyaml stays as pinned
        self.assertEqual(seen["command"][-1], "newlib==1.0")                  # only what is missing is installed

    def test_a_library_outside_the_list_needs_the_admin(self):
        from kernel.catalog.deps import DependencyError, allowed_libraries, ensure_environment

        with self.assertRaises(DependencyError) as caught:
            ensure_environment(Path(self.tmp.name), ("reqeusts-typo",), installer=lambda *_: None,
                               allowed=allowed_libraries())
        self.assertIn("not on Bob's approved library list", str(caught.exception))
        csrf, _client = self.admin()
        saved = self.client.put("/api/admin/libraries", headers={"X-CSRF-Token": csrf}, json={"approved": ["statsmodels"]})
        self.assertEqual(saved.json()["approved"], ["statsmodels"])

    def test_creative_studio_ships_with_bob_and_runs_as_a_plugin(self):
        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        offered = {p["name"]: p for p in self.client.get(f"{base}/packages", headers=h).json()}
        studio = offered["creative-studio"]
        self.assertEqual((studio["origin"], studio["status"], studio["secrets"]), ("built-in", "live", {"api_key": "Gemini API key"}))
        with patch("shutil.which", return_value="/usr/bin/ffmpeg"):   # the server image has ffmpeg
            listed = {p["name"]: p for p in self.client.get("/api/admin/packages", headers=h).json()}
        self.assertFalse([f for f in listed["creative-studio"]["findings"] if f["level"] == "error"])
        self.client.put(f"{base}/packages/creative-studio/enabled", headers=h, json={"enabled": True})
        self.client.put(f"{base}/packages/creative-studio/connection", headers=h, json={"secrets": {"api_key": "key-7"}})
        # It needs no data: no resource to add, and every member of the client can use it.
        refused = self.client.post(f"{base}/resources", headers=h, json={"package_name": "creative-studio",
                                                                          "name": "Creative Studio"})
        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertFalse(offered["creative-studio"]["needs_resources"])
        self.client.post(f"{base}/users", headers=h, json={"identifier": "ana@example.com", "password": "ana-password-1"})
        self.app.state.store.run("UPDATE users SET password_must_change=0")
        ana = {"X-CSRF-Token": self.client.post("/auth/login", json={"identifier": "ana@example.com",
                                                                     "password": "ana-password-1"}).json()["csrf"]}
        mine = {p["name"]: p for p in self.client.get("/api/packages").json()}
        self.assertEqual(mine["creative-studio"]["state"], "everyone")
        conversation = self.client.post("/api/conversations", headers=ana).json()["id"]
        sent = self.client.post(f"/api/conversations/{conversation}/messages", headers=ana,
                                json={"content": "Make a square from this reference."}).json()
        for _ in range(200):
            if self.client.get(f"/api/jobs/{sent['job_id']}").json()["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        call = self.app.state.runner.calls[-1]
        agents = (Path(call["workspace"]) / "AGENTS.md").read_text()
        self.assertIn("### Plugin `creative-studio` (commands: the `bob_plugin_run` tool, plugin `creative-studio`, or `./bob <command>`)", agents)
        self.assertIn("It takes `image-set` files", agents)
        self.assertIn("It needs no resources: everyone in this client can use it.", agents)
        self.assertTrue((Path(call["workspace"]) / ".agents" / "skills" / "creative-studio" / "SKILL.md").exists())
        entry = json.loads(Path(call["environment"]["BOB_PACKAGES_FILE"]).read_text())["creative-studio"]
        self.assertTrue(entry["manifest"].endswith("packages/creative_studio/package.yaml"))

    def test_meta_ads_ships_with_bob_and_takes_its_token_on_connection(self):
        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        self.client.put(f"{base}/packages/meta-ads/enabled", headers=h, json={"enabled": True})
        offered = {p["name"]: p for p in self.client.get(f"{base}/packages", headers=h).json()}["meta-ads"]
        self.assertEqual((offered["origin"], offered["enabled"], offered["connected"]), ("built-in", True, []))
        self.assertIn("System users", offered["secret_help"]["META_ACCESS_TOKEN"])
        self.assertEqual([s["name"] for s in offered["resource_settings"]], ["attribution_window"])
        saved = self.client.put(f"{base}/packages/meta-ads/connection", headers=h,
                                json={"secrets": {"META_ACCESS_TOKEN": "meta-tok-9"}})
        self.assertEqual(saved.json()["connected"], ["META_ACCESS_TOKEN"], saved.text)
        # Each Meta ad account is a resource with its own id (its wiki folder) and settings.
        bad = self.client.post(f"{base}/resources", headers=h, json={"package_name": "meta-ads", "name": "X",
                                                                      "external_id": "act 1/2"})
        self.assertEqual(bad.status_code, 400)
        account = self.client.post(f"{base}/resources", headers=h, json={
            "package_name": "meta-ads", "name": "Meta Demand", "external_id": "777000111"}).json()
        self.assertEqual((account["external_id"], account["settings"]), ("777000111", {"attribution_window": "7d_click"}))
        settings = f"{base}/resources/{account['id']}/settings"
        refused = self.client.put(settings, headers=h, json={"settings": {"attribution_window": "30d_click"}})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("must be one of", refused.text)
        changed = self.client.put(settings, headers=h, json={"settings": {"attribution_window": "1d_click"}}).json()
        self.assertEqual((changed["settings"], changed["set_settings"]), ({"attribution_window": "1d_click"},
                                                                         ["attribution_window"]))
        conversation = self.client.post("/api/conversations", headers=h).json()["id"]
        seen = {}
        runner = self.app.state.runner
        original = runner.run

        async def capture(backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
            seen.update(keys=json.loads(Path(policy.environment["BOB_CONNECTIONS_FILE"]).read_text()),
                        packages=json.loads(Path(policy.environment["BOB_PACKAGES_FILE"]).read_text()),
                        agents=(Path(workspace) / "AGENTS.md").read_text())
            return await original(backend, session_id, prompt, workspace, policy, emit, cancel_event)

        runner.run = capture
        sent = self.client.post(f"/api/conversations/{conversation}/messages", headers=h,
                                json={"content": "How did Meta do last week?"}).json()
        for _ in range(200):
            if self.client.get(f"/api/jobs/{sent['job_id']}").json()["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        self.assertEqual(seen["keys"]["meta-ads"], {"META_ACCESS_TOKEN": "meta-tok-9"})
        info = dict(seen["packages"]["meta-ads"]["resource_info"]["Meta Demand"])
        self.assertTrue(info.pop("id"))
        self.assertEqual(info,
                         {"external_id": "777000111", "wiki_folder": "777000111", "settings": {"attribution_window": "1d_click"}})
        self.assertIn("the `bob_plugin_run` tool, plugin `meta-ads`", seen["agents"])
        self.assertNotIn("meta-tok-9", seen["agents"])

    def test_a_plugins_secret_reaches_only_the_jobs_secret_folder(self):
        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        archive = make_zip(Path(self.tmp.name) / "maker.zip", {
            "maker/package.yaml": "name: maker\nuse_when: Making creatives.\nresources: false\n"
                                  "secrets: {api_key: Provider key}\ncommands: {make: python tools/make.py}\n",
            "maker/tools/make.py": "print('made')\n",
            "maker/skills/make/SKILL.md": "---\nname: make\ndescription: Make a square.\n---\n\nRun make.\n"})
        package = self.client.post("/api/admin/packages?filename=maker.zip", headers=h, content=archive.read_bytes()).json()
        tested = self.client.post(f"/api/admin/packages/{package['id']}/test", headers=h).json()
        self.assertEqual(tested.get("status"), "tested", (package, tested))
        self.client.post(f"/api/admin/packages/{package['id']}/publish", headers=h)
        self.client.put(f"{base}/packages/maker/enabled", headers=h, json={"enabled": True})
        offered = {p["name"]: p for p in self.client.get(f"{base}/packages", headers=h).json()}
        self.assertEqual((offered["maker"]["secrets"], offered["maker"]["connected"]), ({"api_key": "Provider key"}, []))
        self.assertEqual(self.client.put(f"{base}/packages/maker/connection", headers=h,
                                         json={"secrets": {"api_key": ""}}).status_code, 400)
        saved = self.client.put(f"{base}/packages/maker/connection", headers=h, json={"secrets": {"api_key": "key-42"}})
        self.assertEqual(saved.json()["connected"], ["api_key"])
        self.assertNotIn("key-42", json.dumps([dict(r) for r in self.app.state.store.all("SELECT * FROM connections")]))
        self.client.post(f"{base}/users", headers=h, json={"identifier": "ana@example.com", "password": "ana-password-1"})
        self.app.state.store.run("UPDATE users SET password_must_change=0")
        ana = {"X-CSRF-Token": self.client.post("/auth/login", json={"identifier": "ana@example.com",
                                                                     "password": "ana-password-1"}).json()["csrf"]}
        conversation = self.client.post("/api/conversations", headers=ana).json()["id"]
        seen = {}
        runner = self.app.state.runner
        original = runner.run

        async def capture(backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
            path = Path(policy.environment["BOB_CONNECTIONS_FILE"])
            seen.update(path=path, content=json.loads(path.read_text()), workspace=Path(workspace),
                        agents=(Path(workspace) / "AGENTS.md").read_text())
            return await original(backend, session_id, prompt, workspace, policy, emit, cancel_event)

        runner.run = capture
        sent = self.client.post(f"/api/conversations/{conversation}/messages", headers=ana,
                                json={"content": "Make a square."}).json()
        for _ in range(200):
            if self.client.get(f"/api/jobs/{sent['job_id']}").json()["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        self.assertEqual(seen["content"], {"maker": {"api_key": "key-42"}})
        self.assertFalse(seen["path"].is_relative_to(seen["workspace"].parent))
        self.assertFalse(seen["path"].exists())                     # deleted with the job
        self.assertIn("It needs no resources", seen["agents"])

    def test_admin_uploads_tests_publishes_and_a_granted_member_chats_with_the_package(self):
        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        uploaded = self.client.post("/api/admin/packages?filename=sales.zip", headers=h, content=self.archive.read_bytes())
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        package = uploaded.json()
        self.assertEqual((package["status"], package["name"]), ("draft", "sales"))
        self.assertIn(".venv/", package["files"]["ignored"])
        self.assertTrue(package["can_test"])
        tested = self.client.post(f"/api/admin/packages/{package['id']}/test", headers=h).json()
        self.assertEqual(tested["status"], "tested", tested["test"])
        self.assertEqual(self.client.post(f"/api/admin/packages/{package['id']}/publish", headers=h).json()["status"], "live")
        refused = self.client.post(f"{base}/resources", headers=h, json={"package_name": "sales", "name": "Sales North"})
        self.assertEqual(refused.status_code, 409, refused.text)
        offered = {p["name"]: p for p in self.client.get(f"{base}/packages", headers=h).json()}
        self.assertEqual((offered["sales"]["enabled"], offered["google-ads"]["enabled"]), (False, False))
        self.client.put(f"{base}/packages/sales/enabled", headers=h, json={"enabled": True})
        resource = self.client.post(f"{base}/resources", headers=h, json={"package_name": "sales", "name": "Sales North"}).json()
        self.assertEqual(resource["inputs"], {"raw": ["sales.csv"]})
        member = self.client.post(f"{base}/users", headers=h, json={"identifier": "ana@example.com",
                                                                    "password": "ana-password-1"}).json()["user"]["id"]
        outsider = self.client.post(f"{base}/users", headers=h, json={"identifier": "bo@example.com",
                                                                      "password": "bo-password-12"}).json()["user"]["id"]
        granted = self.client.post(f"{base}/resources/{resource['id']}/grants", headers=h,
                                   json={"user_id": member, "permission": "read"})
        self.assertEqual(granted.json()["grants"], {member: "read"})

        # The outsider has no grant: the resource is neither listed nor selectable.
        login = self.client.post("/auth/login", json={"identifier": "bo@example.com", "password": "bo-password-12"}).json()
        bo = {"X-CSRF-Token": login["csrf"]}
        self.assertNotIn(resource["id"], [a["id"] for a in self.client.get("/api/accounts").json()])
        cid = self.client.post("/api/conversations", headers=bo).json()["id"]
        refused = self.client.post(f"/api/conversations/{cid}/account", headers=bo, json={"account_id": resource["id"]})
        self.assertEqual(refused.status_code, 404)

        login = self.client.post("/auth/login", json={"identifier": "ana@example.com", "password": "ana-password-1"}).json()
        ana = {"X-CSRF-Token": login["csrf"]}
        self.app.state.store.run("UPDATE users SET password_must_change=0")
        accounts = self.client.get("/api/accounts").json()
        self.assertEqual([a["id"] for a in accounts], [resource["id"]])
        cid = self.client.post("/api/conversations", headers=ana).json()["id"]
        chosen = self.client.post(f"/api/conversations/{cid}/account", headers=ana, json={"account_id": resource["id"]}).json()
        conversation_id = chosen["conversation_id"]
        info = self.client.get(f"/api/agent-info?conversation_id={conversation_id}").json()
        self.assertEqual(info["account_name"], "Sales North")
        sent = self.client.post(f"/api/conversations/{conversation_id}/messages", headers=ana,
                                json={"content": "Which region sold the most?"}).json()
        for _ in range(200):
            job = self.client.get(f"/api/jobs/{sent['job_id']}").json()
            if job["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        self.assertEqual(job["status"], "completed", job)
        call = self.app.state.runner.calls[-1]
        self.assertIn("- sales [bob_plugin_run tool, plugin sales, or ./bob <command> on stored data]", call["prompt"])
        self.assertIn("Sales North (read, focus)", call["prompt"])
        self.assertNotIn("google-ads", call["prompt"])
        environment = call["environment"]
        self.assertEqual(environment["BOB_ACCOUNT_PERMISSION"], "read")
        self.assertNotIn("BOB_GOOGLE_ADS_RUNTIME_CONFIG", environment)
        self.assertNotIn("BOB_CREATIVE_PROVIDER_CONFIG", environment)
        workspace = Path(call["workspace"])
        self.assertTrue((workspace / ".agents" / "skills" / "sales-review" / "SKILL.md").exists())
        self.assertFalse((workspace / "data").exists())
        self.assertFalse((workspace / ".bob").exists())

        # `./bob run` in that environment runs the package command against the resource.
        from kernel.runtime.cli import run_package_command
        import argparse
        with patch.dict(os.environ, {"BOB_PACKAGES_FILE": environment["BOB_PACKAGES_FILE"]}):
            code = run_package_command(argparse.Namespace(list=False, package_name="sales",
                                                          package_command="summarise", args=["--top", "1"]))
            self.assertEqual(code, 0)
            self.assertEqual(run_package_command(argparse.Namespace(list=False, package_name="other",
                                                                    package_command="summarise", args=[])), 2)

    def wait(self, job_id):
        for _ in range(300):
            job = self.client.get(f"/api/jobs/{job_id}").json()
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.01)
        return job

    def test_one_conversation_uses_google_ads_and_an_uploaded_package_and_reads_the_whole_client_wiki(self):
        from tests.google_fixtures import add_google_account
        from server.app import wiki_root

        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        base = f"/api/admin/clients/{client_id}"
        package = self.client.post("/api/admin/packages?filename=sales.zip", headers=h, content=self.archive.read_bytes()).json()
        self.client.post(f"/api/admin/packages/{package['id']}/test", headers=h)
        self.client.post(f"/api/admin/packages/{package['id']}/publish", headers=h)
        self.client.put(f"{base}/packages/sales/enabled", headers=h, json={"enabled": True})
        sales = self.client.post(f"{base}/resources", headers=h, json={"package_name": "sales", "name": "Sales North"}).json()
        add_google_account(self.app.state.store, client_id, "demand", "1112223333", "Demand")
        users = {}
        for name in ("ana", "bo"):
            users[name] = self.client.post(f"{base}/users", headers=h, json={
                "identifier": f"{name}@example.com", "password": f"{name}-password-123"}).json()["user"]["id"]
            self.client.post(f"{base}/resources/{sales['id']}/grants", headers=h, json={"user_id": users[name], "permission": "read"})
        self.client.post(f"{base}/resources/demand/grants", headers=h, json={"user_id": users["ana"], "permission": "read_write"})
        self.app.state.store.run("UPDATE users SET password_must_change=0")
        shared = wiki_root(client_id) / "shared"
        shared.mkdir(parents=True)
        (shared / "both.md").write_text("---\nresources: [1112223333, sales-north]\n---\n# Funnel vs ads\n")

        def chat(name, text, focus):
            login = self.client.post("/auth/login", json={"identifier": f"{name}@example.com",
                                                          "password": f"{name}-password-123"}).json()
            hh = {"X-CSRF-Token": login["csrf"]}
            cid = self.client.post("/api/conversations", headers=hh).json()["id"]
            cid = self.client.post(f"/api/conversations/{cid}/account", headers=hh, json={"account_id": focus}).json()["conversation_id"]
            sent = self.client.post(f"/api/conversations/{cid}/messages", headers=hh, json={"content": text}).json()
            self.assertEqual(self.wait(sent["job_id"])["status"], "completed")
            return self.app.state.runner.calls[-1]

        # Ana can open both: one workspace, both packages, focus on the Google account, no package named.
        call = chat("ana", "Conversions are down this month, why?", "demand")
        workspace = Path(call["workspace"])
        agents = (workspace / "AGENTS.md").read_text()
        self.assertIn("### Plugin `google-ads` (commands: the `bob_plugin_run` tool, plugin `google-ads`, or `./bob <command>`)", agents)
        self.assertIn("### Plugin `sales` (commands: the `bob_plugin_run` tool, plugin `sales`, or `./bob <command>`)", agents)
        self.assertIn("## Rules of plugin `google-ads`", agents)
        skills = (workspace / ".agents" / "skills" / "INDEX.md").read_text()
        self.assertIn("sales-review", skills)
        self.assertIn("bob-performance-analysis", skills)
        self.assertNotIn("bob-accounts", skills)
        self.assertIn("Plugins and resources in this conversation", call["prompt"])
        self.assertIn("Focus of this chat: Demand (permission read_write)", call["prompt"])
        environment = call["environment"]
        self.assertEqual(environment["BOB_ACCOUNT_PERMISSION"], "read_write")
        self.assertEqual(set(environment["BOB_SCOPE_PACKAGES"].split(",")), {"google-ads", "sales"})
        self.assertIn("sales", json.loads(Path(environment["BOB_PACKAGES_FILE"]).read_text()))
        self.assertEqual(json.loads(environment["BOB_TURN_SOURCES"])["google-ads"], "demand")
        view = Path(environment["BOB_STATE_ROOT"]) / "wiki"
        # The wiki is a read-only copy for every plugin (Bob's own corners aside); pages are saved through Bob.
        self.assertEqual(sorted(p.name for p in view.iterdir() if p.is_symlink()), ["_self-improve", "action-items"])
        self.assertTrue((view / "cross" / "both.md").exists())   # the old shared/ folder is now cross/
        self.assertTrue((view / "1112223333" / "About.md").exists())
        self.assertFalse(os.access(view / "cross" / "both.md", os.W_OK))

        # Bo can open only the sales resource: no Google package or commands, but he reads the whole client wiki.
        call = chat("bo", "Which region sold the most?", sales["id"])
        workspace = Path(call["workspace"])
        self.assertNotIn("google-ads", (workspace / "AGENTS.md").read_text())
        self.assertNotIn("BOB_GOOGLE_ADS_RUNTIME_CONFIG", call["environment"])
        view = workspace.parent / "state" / "wiki"
        self.assertEqual(sorted(p.name for p in view.iterdir() if p.is_symlink()), ["_self-improve", "action-items"])
        self.assertTrue((view / "cross" / "both.md").exists())
        self.assertTrue((view / "1112223333" / "About.md").exists())
        self.client.post("/auth/login", json={"identifier": "bo@example.com", "password": "bo-password-123"})
        self.assertEqual(self.client.get("/api/artifacts/cross/both.md").status_code, 200)
        listed = self.client.get("/api/artifacts").json()
        self.assertEqual((listed[0]["path"], listed[0]["account_name"]), ("Index.md", "Wiki"))
        index = self.client.get("/api/artifacts/Index.md").json()
        self.assertIn("(cross/both.md)", index["content"])
        self.assertEqual(self.client.get("/api/artifacts/1112223333/About.md").status_code, 200)
        listed = {item["customer_id"] for item in self.client.get("/api/artifacts").json()}
        self.assertIn("cross", listed)

    def test_google_ads_ships_as_a_live_built_in_package_and_its_name_is_reserved(self):
        csrf, client_id = self.admin()
        h = {"X-CSRF-Token": csrf}
        listed = self.client.get("/api/admin/packages", headers=h).json()
        google = next(p for p in listed if p["name"] == "google-ads")
        self.assertEqual((google["status"], google["origin"], google["can_test"]), ("live", "built-in", False))
        self.assertEqual([f for f in google["findings"] if f["level"] == "error"], [])
        self.assertIn("bid-budget", " ".join(google["notes"]))
        self.assertEqual(len(google["questions"]), 5)
        files = sales_files()
        files["sales/package.yaml"] = ("name: google-ads\nuse_when: x\ninputs:\n  - name: raw\ncommands:\n"
                                       "  summarise: python tools/summarise.py --raw {inputs.raw} --out {data}/processed\n")
        archive = make_zip(Path(self.tmp.name) / "clash.zip", files)
        pkg = self.client.post("/api/admin/packages?filename=c.zip", headers=h, content=archive.read_bytes()).json()
        self.assertEqual(self.client.post(f"/api/admin/packages/{pkg['id']}/test", headers=h).json()["status"], "tested")
        refused = self.client.post(f"/api/admin/packages/{pkg['id']}/publish", headers=h)
        self.assertEqual(refused.status_code, 400)
        self.assertIn("ships with Bob", refused.json()["detail"])

    def test_members_cannot_use_package_admin_routes(self):
        csrf, client_id = self.admin()
        self.client.post(f"/api/admin/clients/{client_id}/users", headers={"X-CSRF-Token": csrf},
                         json={"identifier": "ana@example.com", "password": "ana-password-1"})
        login = self.client.post("/auth/login", json={"identifier": "ana@example.com", "password": "ana-password-1"}).json()
        response = self.client.post("/api/admin/packages?filename=s.zip",
                                    headers={"X-CSRF-Token": login["csrf"]}, content=self.archive.read_bytes())
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
