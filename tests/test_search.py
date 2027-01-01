"""bob_search: one way to find what Bob knows, for every plugin (kernel.memory.search)."""

import json
import tempfile
import unittest
from pathlib import Path

from kernel.memory.decisions.records import database
from kernel.memory.search import SearchError, find, read_page
from kernel.memory.store import note_outcome, save_result
from kernel.memory.wiki import Provenance, Source, client_wiki
from kernel.runtime.make_live import read_plan, write_plan


class SearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        packages = self.root / "packages.json"
        packages.write_text(json.dumps({"ads": {"resource_info": {"Main": {"wiki_folder": "acct-1"}}}}))
        self.env = {"BOB_SHARED_STATE_ROOT": str(self.root / "shared"), "BOB_CLIENT_INSTANCE_ID": "c1",
                    "BOB_STATE_ROOT": str(self.root / "state"), "BOB_PACKAGES_FILE": str(packages)}
        self.wiki = client_wiki(self.root / "shared", "c1")
        self.page("acct-1/About.md", "About Main", "about", "Monsoon campaigns are excluded.")
        self.page("acct-2/analyses/week.md", "Week 40 funnel", "analysis", "Registrations fell after the monsoon.")

    def page(self, name, title, kind, body):
        path = self.wiki / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: {title}\nkind: {kind}\n---\n{body}\n")

    def paths(self, query, **more):
        return {item["path"] for item in find(query, environment=self.env, **more)}

    def test_it_finds_every_plugins_pages_by_words_and_kind(self):
        self.assertEqual(self.paths("monsoon"), {"wiki/acct-1/About.md", "wiki/acct-2/analyses/week.md"})
        self.assertEqual(self.paths("monsoon", kind="about"), {"wiki/acct-1/About.md"})
        self.assertEqual(self.paths("monsoon", since="2999-01-01"), set())
        self.assertEqual(find("Week 40", environment=self.env)[0]["title"], "Week 40 funnel")
        with self.assertRaises(SearchError):
            find('"*', environment=self.env)

    def test_links_and_replaced_pages_stay_out(self):
        outside = self.root / "secret.md"
        outside.write_text("monsoon secret")
        (self.wiki / "acct-1" / "linked.md").symlink_to(outside)
        self.page(".history/old.md", "Old", "analysis", "monsoon")
        self.assertEqual(len(self.paths("monsoon")), 2)
        for page in ("wiki/../../secret.md", "wiki/acct-1/linked.md", "wiki/.history/old.md", "/etc/hosts", "wiki/none.md"):
            with self.subTest(page), self.assertRaises(SearchError):
                read_page(page, self.env)
        self.assertIn("after the monsoon", read_page("wiki/acct-2/analyses/week.md", self.env)["content"])

    def test_a_long_page_comes_in_parts_that_add_up_to_it(self):
        from kernel.memory.search import LONGEST_PAGE
        text = "".join(f"| row {n} | {n * 7} |\n" for n in range(3000))
        page = self.wiki / "acct-1" / "proposals" / "long.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(text)
        parts, offset = [], 0
        while True:
            part = read_page("wiki/acct-1/proposals/long.md", self.env, offset=offset)
            self.assertLessEqual(len(part["content"]), LONGEST_PAGE)
            parts.append(part["content"])
            if "next_offset" not in part:
                break
            self.assertEqual(part["total_chars"], len(text))
            offset = part["next_offset"]
        self.assertEqual("".join(parts), text)
        self.assertNotIn("next_offset", read_page("wiki/acct-2/analyses/week.md", self.env))

    def test_a_proposal_comes_with_what_makes_it_live_and_whether_it_is(self):
        result = self.root / "result"
        result.mkdir()
        saved = save_result({"kind": "proposal", "title": "T3 budgets", "body": "Two budgets rise.",
                             "proposal": {"changes": [{"id": 1}, {"id": 2}]}}, result,
                            Provenance(sources=(Source("acct-1", "Main", "ads"),)), {}, self.env)
        found = find("T3 budgets", kind="proposal", environment=self.env)[0]
        self.assertEqual((found["proposal"], found["approval_hash"], found["status"]),
                         (saved["proposal"], saved["approval_hash"], "not live"))
        plan_path = self.wiki / saved["proposal"].removeprefix("wiki/")
        plan = dict(read_plan(plan_path), applied=False, applied_at="2026-12-17T10:00:00",
                    apply_results=[{"status": "ok", "id": 1}, {"status": "held", "id": 2, "error": "paused"}])
        write_plan(plan_path, plan)
        note_outcome(plan_path, plan)
        page = read_page(found["path"], self.env)
        self.assertIn("1 held, 1 ok", page["content"])
        self.assertIn("- id 2: held: paused", page["content"])
        self.assertIn("partly live", page["status"])
        note_outcome(plan_path, dict(plan, applied=True, apply_results=[{"status": "ok"}] * 2))     # a retry
        self.assertEqual(read_page(found["path"], self.env)["content"].count("## Made live"), 1)

    def test_decisions_are_those_of_the_resources_in_this_conversation(self):
        for folder in ("acct-1", "acct-2"):
            with database(self.root / "state", folder) as journal:
                journal.execute("INSERT INTO decisions VALUES (?,?,?)", (f"d-{folder}", "2026-12-01", json.dumps(
                    {"recommendation": "Hold spend", "prediction": {"review_date": "2026-12-10"}})))
        found = find("hold spend", environment=self.env)
        self.assertEqual([(item["path"], item["status"]) for item in found], [("decision:d-acct-1", "review due 2026-12-10")])
        self.assertIn("Hold spend", read_page("decision:d-acct-1", self.env)["content"])
        with self.assertRaises(SearchError):
            read_page("decision:d-acct-2", self.env)


if __name__ == "__main__":
    unittest.main()
