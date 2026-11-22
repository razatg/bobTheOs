"""Package contract: upload cleaning, drafting, checks, lifecycle, running commands and resource access."""

import json
import os
import sqlite3
import stat
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from kernel.catalog.check import check_package, has_errors
from kernel.catalog.draft import draft_package
from kernel.catalog.manifest import ManifestError, load_manifest_text, parse_manifest
from kernel.catalog.registry import SCHEMA as PACKAGE_SCHEMA, LifecycleError, PackageRegistry
from kernel.catalog.upload import MACOS_METADATA, UploadError, classify, clean_archive
from kernel.identity import resources as res
from kernel.runtime.run import ResourcePaths, RunError, build_argv, run_command
from kernel.runtime.workspace import PackageContext, prepare_package_workspace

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


def sales_files(prefix: str = "sales/") -> dict[str, str]:
    return {
        f"{prefix}AGENTS.md": "# Sales guide\nUse tools/summarise.py.\n",
        f"{prefix}README.md": README,
        f"{prefix}.agents/skills/sales-review/SKILL.md": SKILL,
        f"{prefix}tools/summarise.py": SCRIPT,
        f"{prefix}tools/save_notes.py": NOTES_SCRIPT,
        f"{prefix}data/raw/sales.csv": "region,units\nnorth,5\nsouth,7\n",
        f"{prefix}data/processed/old.csv": "stale\n",
        f"{prefix}wiki/Index.md": "# old wiki\n",
        f"{prefix}.venv/bin/python": "binary",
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
        result = clean_archive(make_zip(self.root / "s.zip", sales_files()), self.root / "pkg", self.root / "in")
        self.assertEqual(result.kept, ("AGENTS.md", "README.md", "skills/sales-review/SKILL.md",
                                       "tools/save_notes.py", "tools/summarise.py"))
        self.assertEqual(result.offered_inputs, ("raw/sales.csv",))
        self.assertIn(".venv/", result.ignored)
        self.assertIn("wiki/", result.ignored)
        self.assertIn("data/processed/", result.ignored)
        self.assertIn(MACOS_METADATA, result.ignored)
        self.assertTrue((self.root / "pkg" / "skills" / "sales-review" / "SKILL.md").exists())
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
        self.assertEqual(classify(PurePosixPath("random.py"))[0], "ignore")
        self.assertEqual(classify(PurePosixPath("tests/questions.yaml"))[0], "keep")


class DraftAndCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.pkg = root / "pkg"
        self.result = clean_archive(make_zip(root / "s.zip", sales_files()), self.pkg, root / "in")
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

    def test_clean_package_passes_with_a_warning_for_unmentioned_scripts(self):
        findings = check_package(self.pkg, parse_manifest(self.draft.manifest), uploaded=True)
        self.assertFalse(has_errors(findings))
        self.assertIn("The instructions mention tools/save_notes.py, which is not a command; Bob will not run it",
                      [f.message for f in findings])

    def test_uploaded_packages_cannot_write_or_bring_connections(self):
        manifest = parse_manifest({**self.draft.manifest, "writes": "bids", "connection": "google-ads-oauth"})
        messages = " ".join(f.message for f in check_package(self.pkg, manifest, uploaded=True))
        self.assertIn("can only read data", messages)
        self.assertIn("cannot declare a connection", messages)
        self.assertFalse(has_errors(check_package(self.pkg, manifest, uploaded=False)))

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
        (self.pkg / "skills" / "sales-review" / "SKILL.md").write_text("no frontmatter\n")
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

    def test_rejects_non_mapping_yaml_and_bad_yaml(self):
        for text in ("- a\n- b\n", "name: [unclosed"):
            with self.subTest(text=text), self.assertRaises(ManifestError):
                load_manifest_text(text)

    def test_requires_commands_and_unique_inputs(self):
        with self.assertRaises(ManifestError) as caught:
            parse_manifest({"name": "ok", "use_when": "x", "inputs": [{"name": "a"}, {"name": "a"}]})
        self.assertIn("commands is required", str(caught.exception))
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

    def test_upload_test_publish(self):
        record = self.registry.upload(self.archive, "sales", "admin", "admin")
        self.assertEqual((record.status, record.version), ("draft", 1))
        self.assertIn("Bob drafted it", record.notes[0])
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

    def test_settings_goals_external_ids_and_scheduling(self):
        account = res.create_resource(self.store, "c1", "google-ads", "Demand", "admin", external_id="1112223333",
                                      settings={"currency": "INR"})
        self.assertEqual((account.external_id, account.settings), ("1112223333", {"currency": "INR"}))
        with self.assertRaises(ValueError):
            res.create_resource(self.store, "c1", "google-ads", "Other", "admin", external_id="1112223333")
        res.create_resource(self.store, "c2", "google-ads", "Demand", "admin", external_id="1112223333")
        updated = res.update_resource(self.store, account, goals={"objective": "grow"}, is_active=False)
        self.assertEqual((updated.goals, updated.is_active, updated.settings), ({"objective": "grow"}, False, {"currency": "INR"}))
        res.grant(self.store, self.resource, "ana", "read", "admin", can_schedule=True)
        self.assertTrue(res.can_schedule(self.store, "ana", "member", self.resource))
        res.grant(self.store, self.resource, "ana", "read_write", "admin")
        self.assertTrue(res.can_schedule(self.store, "ana", "member", self.resource))
        self.assertFalse(res.can_schedule(self.store, "ana", "member", updated))
        self.assertEqual([g.permission for g in res.client_grants(self.store, "c1")], ["read_write"])
        res.revoke_all(self.store, "c1", "ana")
        self.assertEqual(res.client_grants(self.store, "c1"), [])


class WorkspaceTests(unittest.TestCase):
    def test_workspace_has_skills_for_both_harnesses_rules_and_no_foreign_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_archive(make_zip(root / "s.zip", sales_files()), root / "pkg", root / "in")
            conversation = root / "conv"
            for leftover in ("data", ".bob", "garf"):
                (conversation / "workspace" / leftover).mkdir(parents=True)
            app_root = root / "app"
            app_root.mkdir()
            (app_root / "SOUL.md").write_text("voice")
            (app_root / "bob").write_text("#!/bin/sh\n")
            context = PackageContext("sales", root / "pkg", "Sales by region.", "Sales North")
            workspace = prepare_package_workspace(conversation, context, ResourcePaths(root / "res"), app_root)
            for leftover in ("data", ".bob", "garf"):
                self.assertFalse((workspace / leftover).exists())
            for harness in (".agents", ".claude"):
                self.assertIn("sales-review", (workspace / harness / "skills" / "INDEX.md").read_text())
            agents = (workspace / "AGENTS.md").read_text()
            self.assertIn("Resource: **Sales North**", agents)
            self.assertIn("### Sales guide", agents)
            self.assertTrue((workspace / "wiki").is_symlink())
            self.assertTrue(os.access(workspace / "bob", os.X_OK))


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
        self.assertIn("resource 'Sales North' from the package 'sales'", call["prompt"])
        self.assertNotIn("Google Ads accounts", call["prompt"])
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
        with patch.dict(os.environ, {k: environment[k] for k in ("BOB_PACKAGE_HOME", "BOB_RESOURCE_DIR", "BOB_PACKAGE_PYTHON")}):
            code = run_package_command(argparse.Namespace(list=False, package_name="sales",
                                                          package_command="summarise", args=["--top", "1"]))
            self.assertEqual(code, 0)
            self.assertEqual(run_package_command(argparse.Namespace(list=False, package_name="other",
                                                                    package_command="summarise", args=[])), 2)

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
