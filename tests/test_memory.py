"""Bob's memory is the kernel's: placement from what a turn ran, provenance from the job record,
a read-only wiki for the brain, and plugin knowledge through package.yaml."""

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from kernel.errors import CommandError
from kernel.memory import wiki
from kernel.memory.provenance import job_provenance
from server.agent_runner import compact_codex_event
from kernel.memory.store import save_from_turn
from kernel.memory.wiki import Page, Provenance, Source

DAY = date(2026, 11, 24)
IRF = Source("irf-nov22", "irf-nov22", "irf", "1")
ADS = Source("4445556666", "Demand", "google-ads")


class PlacementTests(unittest.TestCase):
    def test_work_goes_to_what_it_drew_on_and_knowledge_to_fixed_places(self):
        self.assertEqual(wiki.place("analysis", "IRF month on month", ["irf-nov22"], DAY),
                         "irf-nov22/analyses/2026-11-24-irf-month-on-month.md")
        self.assertEqual(wiki.place("analysis", "Spend vs FTU", ["4445556666", "irf-nov22"], DAY),
                         "cross/analyses/2026-11-24-spend-vs-ftu.md")
        self.assertEqual(wiki.place("creative", "Diwali film", [], DAY), "client/creatives/2026-11-24-diwali-film.md")
        self.assertEqual(wiki.place("proposal", "Raise budget", ["4445556666"], DAY),
                         "4445556666/proposals/2026-11-24-raise-budget.md")
        self.assertEqual(wiki.place("metric", "i2r", []), "metrics/i2r.md")
        self.assertEqual(wiki.place("brand", "Tone of voice", []), "client/brand/tone-of-voice.md")
        self.assertEqual(wiki.place("about", "IRF data", ["irf-nov22"]), "irf-nov22/About.md")
        with self.assertRaises(wiki.MemoryError):
            wiki.place("about", "Two", ["a", "b"])
        with self.assertRaises(wiki.MemoryError):
            wiki.place("diary", "x", [])


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wiki = Path(self.tmp.name) / "wiki"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_page_carries_its_provenance_and_a_new_save_supersedes_the_old(self):
        provenance = Provenance((IRF, ADS), ("./bob run irf irf-metrics", "bob_analyze"), "IRF thread (c1)", "ana@x.com")
        first = wiki.save_page(self.wiki, Page("analysis", "Spend vs FTU", "Kolkata fell.", "2025-08..2025-11"),
                               provenance, {"irf-nov22": "irf-nov22", "4445556666": "Demand"}, DAY)
        meta = wiki.front_matter(self.wiki / first)
        self.assertEqual(meta["sources"], ["irf-nov22 (irf v1)", "Demand (google-ads)"])
        self.assertEqual(meta["drew_on"], ["4445556666", "irf-nov22"])
        self.assertEqual(meta["method"], ["./bob run irf irf-metrics", "bob_analyze"])
        self.assertEqual((meta["period"], meta["saved_by"]), ("2025-08..2025-11", "ana@x.com"))
        self.assertIn("# Spend vs FTU", (self.wiki / first).read_text())
        index = (self.wiki / "Index.md").read_text()
        self.assertNotIn("## Demand", index)              # it has no pages of its own
        self.assertEqual(index.count("Spend vs FTU"), 1)           # each page once
        self.assertIn("· uses Demand, irf-nov22", index)
        second = wiki.save_page(self.wiki, Page("analysis", "Spend vs FTU", "Kolkata recovered."), provenance,
                                today=date(2026, 11, 30))
        self.assertFalse((self.wiki / first).exists())
        self.assertEqual(wiki.front_matter(self.wiki / second)["supersedes"], Path(first).name)
        self.assertEqual(len(list((self.wiki / "cross" / "analyses" / ".history").iterdir())), 1)

    def test_proposals_are_one_index_line_that_lists_only_those_not_live(self):
        folder = self.wiki / "4445556666" / "proposals"
        for name, plan in (("live", {"applied": True, "apply_results": [{"status": "ok"}]}),
                           ("partly", {"applied": False, "apply_results": [{"status": "failed"}]}),
                           ("waiting", {"changes": []})):
            (folder / f"{name}.files").mkdir(parents=True)
            (folder / f"{name}.files" / wiki.PROPOSAL_FILE).write_text(json.dumps(plan))
            (folder / f"{name}.md").write_text(f"# Ads: {name}\n")
        (self.wiki / "4445556666" / "reports").mkdir()
        (self.wiki / "4445556666" / "reports" / "status.md").write_text("# Rollout status\n")
        wiki.write_index(self.wiki, {"4445556666": "Demand"})
        index = (self.wiki / "Index.md").read_text()
        self.assertIn("- [Rollout status](4445556666/reports/status.md)", index)
        self.assertIn("- Proposals: 3, 1 live; not live:", index)
        self.assertIn("  - [Ads: partly](4445556666/proposals/partly.md) · partly live · ", index)
        self.assertIn("  - [Ads: waiting](4445556666/proposals/waiting.md) · waiting for approval · ", index)
        self.assertNotIn("Ads: live", index)

    def test_an_older_kt_page_becomes_the_about_page(self):
        (self.wiki / "4445556666").mkdir(parents=True)
        (self.wiki / "4445556666" / "KT.md").write_text("# Account Knowledge\n\n- FTU means first-time user.\n")
        wiki.write_index(self.wiki, {"4445556666": "Demand"})
        about = self.wiki / "4445556666" / "About.md"
        self.assertFalse((self.wiki / "4445556666" / "KT.md").exists())
        self.assertTrue(about.read_text().startswith("# Account Info\n\n- FTU means"))
        self.assertIn("[Account Info](4445556666/About.md)", (self.wiki / "Index.md").read_text())

    def test_declared_knowledge_never_overwrites_a_page(self):
        page = Page("metric", "i2r", "Registrations / installs.")
        origin = Provenance(origin="plugin knowledge: irf v1")
        self.assertEqual(wiki.ensure_page(self.wiki, page, origin), "metrics/i2r.md")
        (self.wiki / "metrics" / "i2r.md").write_text("# i2r\n\nEdited by the team.\n")
        self.assertIsNone(wiki.ensure_page(self.wiki, page, origin))
        self.assertIn("Edited by the team", (self.wiki / "metrics" / "i2r.md").read_text())


class ViewTests(unittest.TestCase):
    def test_the_brain_reads_everything_and_writes_only_where_built_in_commands_do(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client_wiki = root / "wiki"
            (client_wiki / "4445556666").mkdir(parents=True)
            (client_wiki / "4445556666" / "About.md").write_text("# Account Info\n")
            (client_wiki / "irf-nov22").mkdir()
            (client_wiki / "irf-nov22" / "About.md").write_text("# IRF\n")
            (client_wiki / "shared").mkdir()
            (client_wiki / "shared" / "old.md").write_text("# Old cross page\n")
            view = root / "view"
            wiki.build_view(view, client_wiki, ["4445556666"], {"4445556666": "Demand", "irf-nov22": "IRF"})
            self.assertTrue((view / "4445556666").is_symlink())
            self.assertFalse((view / "irf-nov22").is_symlink())
            self.assertTrue((view / "cross" / "old.md").exists())       # shared/ became cross/
            self.assertFalse((client_wiki / "shared").exists())
            with self.assertRaises(PermissionError):
                (view / "irf-nov22" / "About.md").write_text("plugin's own memory")
            with self.assertRaises(PermissionError):
                (view / "notes.md").write_text("x")
            (view / "4445556666" / "proposal.md").write_text("built-in command output")
            self.assertTrue((client_wiki / "4445556666" / "proposal.md").exists())
            wiki.build_view(view, client_wiki, [], {})                  # a read-only view is rebuilt cleanly
            self.assertFalse((view / "4445556666").is_symlink())


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = root / "metadata.sqlite3"
        with sqlite3.connect(self.db) as db:
            db.executescript("""
                CREATE TABLE resources (id TEXT, client_instance_id TEXT, package_name TEXT, name TEXT, external_id TEXT, is_active INTEGER);
                CREATE TABLE packages (name TEXT, version INTEGER, status TEXT);
                CREATE TABLE job_events (job_id TEXT, event_id INTEGER, event_type TEXT, payload TEXT);
                CREATE TABLE conversations (id TEXT, title TEXT);
                CREATE TABLE users (id TEXT, email_or_identifier TEXT);
                INSERT INTO resources VALUES ('r1','c1','irf','IRF Nov22','irf-nov22',1), ('r2','c1','google-ads','Demand','444-555-6666',1),
                                             ('r3','c1','irf','IRF Old','irf-old',1);
                INSERT INTO packages VALUES ('irf', 1, 'live');
                INSERT INTO conversations VALUES ('conv', 'IRF month on month');
                INSERT INTO users VALUES ('u1', 'ana@example.com');
            """)
            events = [
                {"type": "item.completed", "item": {"type": "command_execution", "tool": "bob", "subcommand": "run",
                 "action": "irf", "command_name": "irf-metrics", "resource": "IRF Nov22", "exit_code": 0}},
                {"type": "item.completed", "item": {"type": "command_execution", "tool": "bob", "subcommand": "run",
                 "action": "irf", "command_name": "rank-city-mom", "resource": "IRF Old", "exit_code": 2}},
                {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "bob_resolve_dates", "status": "completed"}},
            ]
            db.executemany("INSERT INTO job_events VALUES ('job',?,'agent',?)",
                           [(i, json.dumps(e)) for i, e in enumerate(events)])
        packages = root / "packages.json"
        google = Path(__file__).resolve().parents[1] / "packages" / "google_ads"
        packages.write_text(json.dumps({"irf": {"resources": {"IRF Nov22": "/x", "IRF Old": "/y"}},
                                        "google-ads": {"resources": {"Demand": "/z"}, "package_dir": str(google),
                                                       "manifest": str(google / "package.yaml")}}))
        self.env = {"BOB_METADATA_DB": str(self.db), "BOB_CLIENT_INSTANCE_ID": "c1", "BOB_HOST_JOB_ID": "job",
                    "BOB_PACKAGES_FILE": str(packages), "BOB_SCHEDULE_CONVERSATION_ID": "conv",
                    "BOB_SCHEDULE_USER_ID": "u1", "BOB_SHARED_STATE_ROOT": str(root / "state"),
                    "BOB_TURN_SOURCES": json.dumps({"google-ads": "r2"})}

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, event):
        with sqlite3.connect(self.db) as db:
            db.execute("INSERT INTO job_events VALUES ('job',99,'agent',?)", (json.dumps(event),))

    def test_sources_come_from_successful_commands_not_from_the_brain(self):
        provenance, names = job_provenance(self.env, {"bob_analyze": "google-ads"})
        self.assertEqual([s.label() for s in provenance.sources], ["IRF Nov22 (irf v1)"])   # the failed run is not a source
        self.assertEqual(provenance.method, ("./bob run irf irf-metrics", "bob_resolve_dates"))
        self.assertEqual((provenance.thread, provenance.saved_by), ("IRF month on month (conv)", "ana@example.com"))
        self.assertEqual(names["4445556666"], "Demand")
        self.add({"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "bob_analyze", "status": "completed"}})
        provenance, _ = job_provenance(self.env, {"bob_analyze": "google-ads"})
        self.assertEqual(provenance.folders, ["4445556666", "irf-nov22"])

    def test_the_account_a_call_names_is_its_source_by_name_or_its_own_id(self):
        self.env["BOB_TURN_SOURCES"] = "{}"   # several accounts and none in focus, as from the person's own AI
        call = {"type": "mcp_tool_call", "server": "bob", "tool": "bob_analyze",
                "arguments": {"plugin": "google-ads", "resource": "4445556666"}, "status": "completed"}
        self.add(compact_codex_event({"type": "item.completed", "item": call}))
        provenance, _ = job_provenance(self.env, {"bob_analyze": "ability:analysis"})
        self.assertEqual(provenance.folders, ["4445556666", "irf-nov22"])

    def test_saving_from_a_turn_places_attaches_and_links(self):
        attachment = Path(self.tmp.name) / "workspace" / "out.csv"
        attachment.parent.mkdir()
        attachment.write_text("city,ftu\nPune,3\n")
        env = {**self.env, "BOB_EXPLORATION_DIR": str(attachment.parent / ".wings-it"),
               "BOB_STATE_ROOT": str(Path(self.tmp.name) / "conv-state")}
        saved = save_from_turn("analysis", "IRF by tier", "| Tier | FTU |", period="2025-08..2025-11",
                               files=["out.csv"], environment=env)
        self.assertTrue(saved["saved"].startswith("irf-nov22/analyses/"))
        self.assertEqual(saved["link"], f"[[artifact:wiki/{saved['saved']}|IRF by tier]]")
        page = Path(self.tmp.name) / "state" / "clients" / "c1" / "wiki" / saved["saved"]
        self.assertTrue((page.with_suffix(".files") / "out.csv").exists())
        # The CSV has its own link (not the page's), and the page lists it for people reading the wiki.
        file_link = saved["files"]["out.csv"]
        self.assertEqual(file_link, f"[[artifact:wiki/{saved['saved'][:-3]}.files/out.csv|out.csv]]")
        self.assertIn("a page link is not a file link", saved["note"])
        self.assertIn(f"## Attached files\n\n- [out.csv]({page.stem}.files/out.csv)", page.read_text())
        # The chat keeps the link as is, and the wiki viewer opens the file.
        from server.app import CUSTOMER_ARTIFACT_SUFFIXES, _safe_artifact_marker, visible_artifact_path
        self.assertEqual(set(CUSTOMER_ARTIFACT_SUFFIXES), wiki.VIEWABLE)   # one list of what the viewer opens
        target = file_link[len("[[artifact:"):file_link.index("|")]
        self.assertEqual(_safe_artifact_marker(target, "out.csv"), file_link)
        self.assertTrue(visible_artifact_path(Path(target).relative_to("wiki")))
        about = save_from_turn("about", "IRF Old", "Older extract.", resource="IRF Old", environment=env)
        self.assertEqual(about["saved"], "irf-old/About.md")
        with self.assertRaises(CommandError):
            save_from_turn("analysis", "x", "y", files=["../../etc/passwd"], environment=env)
        with self.assertRaises(CommandError):
            save_from_turn("diary", "x", "y", environment=env)


class ContractTests(unittest.TestCase):
    def test_a_plugin_declares_what_it_produces_and_the_knowledge_it_brings(self):
        from kernel.catalog.manifest import ManifestError, parse_manifest

        base = {"name": "irf", "use_when": "IRF funnel.", "commands": {"m": "python tools/m.py"}}
        manifest = parse_manifest({**base, "produces": ["analysis"],
                                   "knowledge": [{"file": "knowledge/i2r.md", "kind": "metric", "title": "i2r"},
                                                 {"file": "knowledge/about.md", "kind": "about"}]})
        self.assertEqual(manifest.produces, ("analysis",))
        self.assertEqual([(k.kind, k.title) for k in manifest.knowledge], [("metric", "i2r"), ("about", "About")])
        with self.assertRaises(ManifestError):
            parse_manifest({**base, "produces": ["memory"]})
        with self.assertRaises(ManifestError):
            parse_manifest({**base, "knowledge": [{"file": "../wiki/x.md", "kind": "metric", "title": "x"}]})

    def test_run_commands_record_the_plugin_command_and_resource(self):
        from server.agent_runner import compact_codex_event

        event = compact_codex_event({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0,
                                     "command": './bob run irf irf-metrics --resource "IRF Nov22" --top 5'}})
        self.assertEqual((event["item"]["action"], event["item"]["command_name"], event["item"]["resource"]),
                         ("irf", "irf-metrics", "IRF Nov22"))


if __name__ == "__main__":
    unittest.main()
