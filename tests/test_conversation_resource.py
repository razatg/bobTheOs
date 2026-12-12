"""Which account a command is for, for every plugin: the one it names, else the only one, else the chat's
focus. With several and none of these, Bob stops and lists them; it never guesses."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel.runtime.cli import ENV_PACKAGES, ENV_RESOURCE, conversation_resource, pick_resource, plugin_environment
from kernel.runtime.run import RunError


def package(*names, focus=None):
    entry = {"resources": {name: f"/r/{name}" for name in names},
             "resource_info": {name: {"external_id": f"{i}{i}{i}-{i}{i}{i}-{i}{i}{i}{i}", "settings": {"n": i}}
                               for i, name in enumerate(names, 1)}}
    return dict(entry, focus=focus) if focus else entry


class PickResourceTests(unittest.TestCase):
    def test_a_named_resource_wins_by_name_or_by_its_own_id(self):
        both = package("Demand", "Supply", focus="Demand")
        self.assertEqual(pick_resource("ads", both, "Supply"), "Supply")
        self.assertEqual(pick_resource("ads", both, "2222222222"), "Supply")
        self.assertEqual(pick_resource("ads", both, "222-222-2222"), "Supply")

    def test_the_only_resource_needs_no_name_and_several_use_the_chats_focus(self):
        self.assertEqual(pick_resource("ads", package("Demand")), "Demand")
        self.assertEqual(pick_resource("ads", package("Demand", "Supply", focus="Supply")), "Supply")

    def test_several_with_no_focus_or_an_unknown_name_stop_and_list_them(self):
        with self.assertRaisesRegex(RunError, "name the resource with --resource; ads has: Demand, Supply"):
            pick_resource("ads", package("Demand", "Supply"))
        with self.assertRaisesRegex(RunError, "no resource 'Brand'.*Demand, Supply"):
            pick_resource("ads", package("Demand", "Supply", focus="Demand"), "Brand")


class GoogleCommandsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "packages.json"

    def env(self, entry, **extra):
        self.file.write_text(json.dumps({"google-ads": entry}))
        return {ENV_PACKAGES: str(self.file), **extra}

    def test_a_command_gets_its_accounts_id_and_settings_and_another_only_when_named(self):
        both = package("Demand", "Supply", focus="Demand")
        self.assertEqual(conversation_resource("google-ads", environment=self.env(both)),
                         {"name": "Demand", "external_id": "111-111-1111", "settings": {"n": 1}, "goals": {}})
        self.assertEqual(conversation_resource("google-ads", "Supply", self.env(both))["settings"], {"n": 2})
        self.assertIsNone(conversation_resource("meta-ads", environment=self.env(both)))

    def test_bobs_own_tools_hand_plugin_code_the_resource_the_rule_picks(self):
        tmp = Path(self.file).parent
        both = package("Demand", "Supply", focus="Demand")
        both["resources"] = {name: str(tmp / name) for name in both["resources"]}
        found = plugin_environment("google-ads", environment=self.env(both))
        self.assertEqual((found["BOB_RESOURCE_NAME"], found["BOB_RESOURCE_ID"]), ("Demand", "111-111-1111"))
        self.assertEqual(found["BOB_DATA_DIR"], str(tmp / "Demand" / "data"))
        self.assertEqual(plugin_environment("google-ads", environment=self.env(both, **{ENV_RESOURCE: "Supply"}))
                         ["BOB_SETTINGS"], '{"n": 2}')
        self.assertEqual(plugin_environment("google-ads", environment=self.env(package("Demand", "Supply"))), {})

    def test_google_reads_only_the_account_its_run_was_handed(self):
        from packages.google_ads.tools.platform.errors import CommandError
        from packages.google_ads.tools.platform.core import load_profile
        handed = {"BOB_RESOURCE_ID": "111-111-1111", "BOB_RESOURCE_NAME": "Demand", "BOB_SETTINGS": '{"currency": "INR"}',
                  "BOB_GOALS": '{"north_star": "installs"}'}
        with patch.dict(os.environ, handed):
            profile = load_profile()
            self.assertEqual((profile["google_ads_customer_id"], profile["account_name"], profile["currency"]),
                             ("1111111111", "Demand", "INR"))
            self.assertEqual(profile["goals"]["north_star"], "installs")
            with self.assertRaises(CommandError), patch("sys.stderr"):
                load_profile(customer="2222222222")
        with patch.dict(os.environ, {"BOB_RESOURCE_ID": ""}), self.assertRaises(CommandError), patch("sys.stderr"):
            load_profile()

    def test_bob_resource_option_is_taken_out_before_the_command_parses_it(self):
        from lib.bob.cli import _take_resource
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_RESOURCE, None)
            self.assertEqual(_take_resource(["resources", "--resource", "Supply"]), ["resources"])
            self.assertEqual(os.environ[ENV_RESOURCE], "Supply")
            self.assertEqual(_take_resource(["run", "meta-ads", "report", "--resource", "X"]),
                             ["run", "meta-ads", "report", "--resource", "X"])


if __name__ == "__main__":
    unittest.main()
