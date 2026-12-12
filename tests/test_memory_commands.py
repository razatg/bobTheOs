"""Bob's memory commands work for any plugin's resource, not only Google Ads accounts (kernel.memory.commands)."""

import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from kernel.memory.commands import conversation_resource, decision, memory_brief
from kernel.memory.search import search
from kernel.runtime.cli import ENV_PACKAGES
from kernel.runtime.run import RunError


def package(*names, folder_prefix="", focus=None, goals=None):
    return {"resources": {name: f"/tmp/{name}" for name in names},
            "resource_info": {name: {"external_id": "", "wiki_folder": f"{folder_prefix}{name.lower()}",
                                     "settings": {"window": "7d"}, "goals": goals or {}} for name in names},
            **({"focus": focus} if focus else {})}


class MemoryCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.file = self.root / "packages.json"

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, packages):
        self.file.write_text(json.dumps(packages))
        return {ENV_PACKAGES: str(self.file), "BOB_STATE_ROOT": str(self.root)}

    def test_the_resource_is_the_named_one_else_the_focus_else_the_only_one(self):
        both = {"funnel": package("India", "Brazil", focus="Brazil", goals={"objective": "grow"}),
                "meta-ads": package("Demand", folder_prefix="act-")}
        found = conversation_resource(environment=self.env(both))
        self.assertEqual((found["plugin"], found["name"], found["folder"], found["goals"]),
                         ("funnel", "Brazil", "brazil", {"objective": "grow"}))
        self.assertEqual(conversation_resource("Demand", self.env(both))["folder"], "act-demand")
        with self.assertRaises(RunError):
            conversation_resource(environment=self.env({**both, "funnel": package("India", "Brazil")}))
        with self.assertRaises(RunError):
            conversation_resource("Nowhere", self.env(both))

    def test_a_decision_is_recorded_searched_and_briefed_under_any_resources_folder(self):
        resource = conversation_resource(environment=self.env({"funnel": package("India", goals={"objective": "grow"})}))
        evidence = self.root / "wiki" / "india" / "analyses" / "week.md"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("Registrations fell 12% week on week.")
        record = self.root / "record.json"
        record.write_text(json.dumps({
            "situation": "Registrations fell", "recommendation": "Hold spend",
            "prediction": {"direction": "lower", "metric": "cost", "days": 7, "baseline": 100},
            "evidence": [{"source": "wiki/india/analyses/week.md", "operation": {"read": "week"}}]}))
        saved = decision(Namespace(action="record", input=str(record)), resource, self.root)
        self.assertEqual((saved["account"], saved["goals"], saved["settings"]), ("india", {"objective": "grow"}, {"window": "7d"}))
        self.assertEqual(decision(Namespace(action="show", id=saved["decision_id"]), resource, self.root)["situation"],
                         "Registrations fell")
        self.assertTrue(search(self.root, "india", "registrations"))
        brief = memory_brief(self.root, "india", resource["goals"])
        self.assertEqual(([item["decision_id"] for item in brief["history"]], brief["goals"]),
                         ([saved["decision_id"]], {"objective": "grow"}))


if __name__ == "__main__":
    unittest.main()
