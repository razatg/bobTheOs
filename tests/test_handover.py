"""`./bob run` hands files between plugins and saves a plugin's result to Bob's memory (kernel.runtime.handover)."""

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel import handoff
from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.memory import wiki
from kernel.runtime import cli, handover
from kernel.runtime.run import ResourcePaths

MAKER = """
name: maker
use_when: Making creatives.
commands:
  make: python make.py
produces: [creative]
accepts: [image-set]
secrets: {api_key: Provider key}
network: [api.example.com]
timeout: 900
resources: false
"""

# A plugin script: reads the image set it was given, the secret, and leaves a page with one output.
SCRIPT = r'''
import json, os, sys, shutil
from pathlib import Path
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
image_set = Path(args["--images"])
doc = json.loads(image_set.read_text())
secret = json.loads(Path(os.environ["BOB_SECRETS_FILE"]).read_text())["api_key"]
out = Path(os.environ["BOB_RESULT_DIR"])
(out / "outputs").mkdir()
shutil.copyfile(image_set.parent / doc["images"][0]["file"], out / "outputs" / "a.png")
(out / "creative.json").write_text(json.dumps({"type": "creative", "version": 1, "run_id": "r1", "source": doc["source"],
    "outputs": [{"file": "outputs/a.png", "media": "image", "derived_from": ["111"], "status": "pending"}]}))
(out / "page.md").write_text("# Diwali refresh\n\n![a](outputs/a.png)\n\nKey ends " + secret[-2:] + "\n")
(out / "result.json").write_text(json.dumps({"kind": "creative", "title": "Diwali refresh", "body_file": "page.md",
    "files": ["outputs/a.png", "creative.json"], "editable": True}))
print("made one")
'''


class ManifestTests(unittest.TestCase):
    def test_sandbox_fields_are_checked(self):
        manifest = load_manifest_text(MAKER)
        self.assertEqual((manifest.accepts, manifest.network, manifest.timeout, manifest.resources),
                         (("image-set",), ("api.example.com",), 900, False))
        with self.assertRaises(ManifestError) as caught:
            load_manifest_text(MAKER.replace("[image-set]", "[spreadsheet]").replace("900", "99999"))
        self.assertIn("accepts may list only", str(caught.exception))
        self.assertIn("timeout must be", str(caught.exception))


class FormatTests(unittest.TestCase):
    def test_files_must_stay_beside_the_document(self):
        doc = {"type": "image-set", "version": 1, "images": [{"id": "1", "file": "../secret.png"}]}
        self.assertIn("relative path", handoff.check(doc)[0])
        self.assertEqual(handoff.check({**doc, "images": [{"id": "1", "file": "a.png"}]}), [])


class HandoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.shared = root / "shared"
        self.wiki = wiki.client_wiki(self.shared, "c1")
        self.state = root / "conv" / "state"
        self.workspace = root / "conv" / "workspace"
        for folder in (self.wiki, self.state, self.workspace):
            folder.mkdir(parents=True)
        # Another plugin's image set, in a folder it writes (here: the client wiki).
        images = self.wiki / "4445556666" / "sources"
        images.mkdir(parents=True)
        (images / "111.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        (images / "image-set.json").write_text(json.dumps({
            "type": "image-set", "version": 1, "title": "LOW images",
            "source": {"plugin": "ads", "resource": "r2", "ref": "private/manifest.json"},
            "images": [{"id": "111", "file": "111.png", "width": 1, "height": 1, "label": "LOW"}]}))
        self.image_set = images / "image-set.json"
        # The maker plugin, live, with one access-only resource.
        home = root / "packages" / "maker"
        (home / "package").mkdir(parents=True)
        (home / "manifest.yaml").write_text(MAKER)
        (home / "package" / "make.py").write_text(SCRIPT)
        self.resource = root / "resources" / "studio"
        packages = self.state / "packages.json"
        packages.write_text(json.dumps({"maker": {"home": str(home), "python": sys.executable,
                                                  "resources": {"Studio": str(self.resource)}}}))
        secrets = root / "secret" / "connections.json"
        secrets.parent.mkdir()
        secrets.write_text(json.dumps({"maker": {"api_key": "key-42"}}))
        self.db = root / "metadata.sqlite3"
        with sqlite3.connect(self.db) as db:
            db.executescript("""
                CREATE TABLE resources (id TEXT, client_instance_id TEXT, package_name TEXT, name TEXT, external_id TEXT, is_active INTEGER);
                CREATE TABLE packages (name TEXT, version INTEGER, status TEXT);
                CREATE TABLE conversations (id TEXT, title TEXT);
                CREATE TABLE users (id TEXT, email_or_identifier TEXT);
                INSERT INTO resources VALUES ('r1','c1','maker','Studio','',1), ('r2','c1','ads','Demand','444-555-6666',1);
                INSERT INTO packages VALUES ('maker', 3, 'live');
                INSERT INTO users VALUES ('u1', 'ana@example.com');
            """)
        self.env = {"BOB_PACKAGES_FILE": str(packages), "BOB_STATE_ROOT": str(self.state),
                    "BOB_EXPLORATION_DIR": str(self.workspace / "exploration"),
                    "BOB_SHARED_STATE_ROOT": str(self.shared), "BOB_CLIENT_INSTANCE_ID": "c1",
                    "BOB_METADATA_DB": str(self.db), "BOB_SCHEDULE_USER_ID": "u1",
                    handover.ENV_CONNECTIONS: str(secrets), "BOB_PACKAGE_SANDBOX": "process"}
        wiki.build_view(self.state / "wiki", self.wiki, [], {"4445556666": "Demand"})

    def tearDown(self):
        wiki.remove(self.state / "wiki")
        self.tmp.cleanup()

    def run_bob(self, *args, command="make"):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.run_package_command(argparse.Namespace(package_name="maker", package_command=command,
                                                              list=False, args=list(args)))
        return code, out.getvalue(), err.getvalue()

    def test_a_handed_image_set_becomes_a_page_with_the_kernel_writing_it(self):
        code, out, err = self.run_bob("--images", str(self.image_set))
        self.assertEqual(code, 0, err)
        self.assertIn("made one", out)
        self.assertIn("Saved to the wiki: [[artifact:wiki/4445556666/creatives/", out)
        page = next((self.wiki / "4445556666" / "creatives").glob("*-diwali-refresh.md"))
        meta = wiki.front_matter(page)
        # It drew on the account the image set came from; the access-only studio resource is not a source.
        self.assertEqual((meta["drew_on"], meta["method"], meta["editable"]),
                         (["4445556666"], ["./bob run maker make"], True))
        text = page.read_text()
        self.assertIn(f"]({page.stem}.files/outputs/a.png)", text)   # links point at the attached files
        self.assertIn(f"outputs/a.png: [[artifact:wiki/4445556666/creatives/{page.stem}.files/outputs/a.png|a.png]]", out)
        self.assertIn("creative.json: no link", out)                 # the viewer can't open JSON, and says so
        self.assertIn("## Attached files\n\n- creative.json\n", text)  # listed by name; a.png is linked already
        self.assertNotIn(f"- [a.png]", text)
        self.assertIn("Key ends 42", text)                          # the secret reached the run only
        self.assertTrue((page.with_suffix(".files") / "creative.json").exists())
        self.assertTrue((self.state / "wiki" / page.relative_to(self.wiki)).exists())  # shown to Bob at once
        self.assertEqual(list((self.resource / "handed").iterdir()), [])                # copies removed
        self.assertFalse(any(p.name.startswith("maker-") for p in Path(self.env[handover.ENV_CONNECTIONS]).parent.iterdir()))

    def test_a_second_run_replaces_the_page_and_keeps_the_old_one(self):
        self.run_bob("--images", str(self.image_set))
        self.run_bob("--images", str(self.image_set))
        folder = self.wiki / "4445556666" / "creatives"
        self.assertEqual(len(list(folder.glob("*.md"))), 1)
        self.assertEqual(len([p for p in (folder / ".history").iterdir() if p.suffix == ".files"]), 1)

    def test_files_outside_the_conversation_and_unaccepted_types_are_refused(self):
        outside = Path(self.tmp.name) / "elsewhere.json"
        outside.write_text("{}")
        code, _out, err = self.run_bob("--images", str(outside))   # not a conversation file: passed as text
        self.assertNotEqual(code, 0)
        creative = self.workspace / "creative.json"
        creative.write_text(json.dumps({"type": "creative", "version": 1, "outputs": []}))
        code, _out, err = self.run_bob("--images", str(creative))
        self.assertEqual(code, 2)
        self.assertIn("does not take creative files", err)

    def test_a_long_argument_is_text_not_a_file_name(self):
        long_json = json.dumps({"fields": ["spend"] * 40})   # over 255 characters: no file could have this name
        self.assertGreater(len(long_json), 255)
        self.assertIsNone(handover._conversation_file(long_json, [self.workspace]))
        self.assertIsNone(handover._conversation_file("x/" + "y" * 300, [self.workspace]))

    def test_a_plugin_without_its_connection_does_not_run(self):
        Path(self.env[handover.ENV_CONNECTIONS]).write_text("{}")
        code, _out, err = self.run_bob("--images", str(self.image_set))
        self.assertEqual(code, 2)
        self.assertIn("not connected for this client (missing: Provider key)", err)

    def test_for_names_the_target_when_nothing_was_handed_over(self):
        home = Path(json.loads(Path(self.env["BOB_PACKAGES_FILE"]).read_text())["maker"]["home"])
        (home / "package" / "make.py").write_text(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['BOB_RESULT_DIR'])\n"
            "(out / 'result.json').write_text(json.dumps({'kind': 'creative', 'title': 'Brand square', 'body': 'Made.'}))\n")
        code, out, err = self.run_bob()
        self.assertEqual(code, 0, err)
        self.assertIn("wiki/client/creatives/", out)          # made for the brand in general
        code, out, err = self.run_bob("--for", "Demand")
        self.assertIn("wiki/4445556666/creatives/", out)      # made for the account it names

    def test_a_command_as_the_docs_write_it_gets_keys_under_the_codes_own_names(self):
        home = Path(json.loads(Path(self.env["BOB_PACKAGES_FILE"]).read_text())["maker"]["home"])
        (home / "manifest.yaml").write_text(MAKER.replace(
            "secrets: {api_key: Provider key}",
            "secrets:\n  API_TOKEN: {label: Provider token, get_from: the provider's admin}\n"
            "  SERVICE_KEY_FILE: Service account JSON"))
        (home / "package" / "show.py").write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "print(sys.argv[1], os.environ['API_TOKEN'][-2:], Path(os.environ['SERVICE_KEY_FILE']).read_text(),\n"
            "      os.environ['BOB_OUTPUT_DIR'] == os.environ['BOB_DATA_DIR'])\n")
        Path(self.env[handover.ENV_CONNECTIONS]).write_text(json.dumps(
            {"maker": {"API_TOKEN": "tok-99", "SERVICE_KEY_FILE": '{"type": "service_account"}'}}))
        code, out, err = self.run_bob("show.py", "hello", command=".venv/bin/python")   # as a laptop README says
        self.assertEqual(code, 0, err)
        self.assertEqual(out.split(), ["hello", "99", '{"type":', '"service_account"}', "True"])
        leftovers = [p.name for p in Path(self.env[handover.ENV_CONNECTIONS]).parent.iterdir() if p.name != "connections.json"]
        self.assertEqual(leftovers, [])                                   # key files removed after the run
        code, _out, err = self.run_bob("-c", "print(1)", command="bash")
        self.assertEqual(code, 2)
        self.assertIn("'bash' is not a command of plugin maker", err)


    def test_a_keyed_plugin_runs_through_bobs_tool_not_the_shell(self):
        from lib.bob.mcp.server import bob_plugin_run
        from server.agent_runner import compact_codex_event

        env = {**self.env, "BOB_EXPLORATION_DIR": str(self.workspace / "exploration")}
        with patch.dict(os.environ, env):
            answer = bob_plugin_run("maker", f"make --images {self.image_set}")
        self.assertEqual(answer["exit_code"], 0, answer)
        self.assertIn("made one", answer["output"])
        self.assertIn("Saved to the wiki", answer["output"])
        shell = {key: value for key, value in self.env.items() if key != handover.ENV_CONNECTIONS}
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, shell, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.run_package_command(argparse.Namespace(package_name="maker", package_command="make",
                                                              list=False, args=["--images", str(self.image_set)]))
        self.assertEqual(code, 2)
        self.assertIn("run it with the bob_plugin_run tool", err.getvalue())
        event = compact_codex_event({"type": "item.completed", "item": {
            "type": "mcp_tool_call", "server": "bob", "tool": "bob_plugin_run", "status": "completed",
            "arguments": {"plugin": "maker", "command": "make --resource Studio --images x.json"}}})
        self.assertEqual({k: event["item"].get(k) for k in ("tool", "subcommand", "action", "command_name", "resource")},
                         {"tool": "bob", "subcommand": "run", "action": "maker", "command_name": "make",
                          "resource": "Studio"})   # recorded as the ./bob run it performs: label, method, sources
        from lib.bob.mcp.tools import BOB_TOOLS
        from server.app import _step_plugin
        self.assertEqual([_step_plugin(item, BOB_TOOLS) for item in (
            event["item"], {"tool": "bob", "subcommand": "fetch"}, {"type": "mcp_tool_call", "tool": "bob_analyze", "plugin": "google-ads"},
            {"type": "mcp_tool_call", "tool": "bob_memory_save"}, {"tool": "bob", "subcommand": "ledger"})],
            ["maker", "google-ads", "google-ads", None, None])   # what the Sessions page lists as plugins used


if __name__ == "__main__":
    unittest.main()
