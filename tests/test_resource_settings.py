"""Settings a plugin declares per resource (kernel.catalog.settings): declared, checked, defaulted, handed to runs."""
import json
import unittest

from kernel.catalog.manifest import ManifestError, dump_manifest, load_manifest_text
from kernel.catalog.settings import SettingsError, check_values, effective, merged
from kernel.runtime import handover

MANIFEST = """
name: reader
use_when: Reading an ad account.
commands: {report: python report.py}
resource_settings:
  window: {label: Window, choices: [1d_click, 7d_click], default: 7d_click}
  target: {label: Target cost, type: number}
  footer: {label: Footer, type: text, default: ""}
"""


class ResourceSettingsTests(unittest.TestCase):
    def setUp(self):
        self.specs = load_manifest_text(MANIFEST).resource_settings

    def test_a_manifest_declares_settings_and_keeps_them_when_saved_again(self):
        self.assertEqual([(s.name, s.kind) for s in self.specs], [("window", "choice"), ("target", "number"),
                                                                  ("footer", "text")])
        again = load_manifest_text(dump_manifest(load_manifest_text(MANIFEST).to_dict()))
        self.assertEqual(again.resource_settings, self.specs)

    def test_bad_declarations_are_explained(self):
        cases = {
            "resource_settings: {Window: {label: W, choices: [a]}}": "lowercase letters",
            "resource_settings: {w: {choices: [a]}}": "needs a label",
            "resource_settings: {w: {label: W, type: date}}": "choices: [...] or type: number or text",
            "resource_settings: {w: {label: W, choices: [a], default: b}}": "default: must be one of a",
            "resources: false\nresource_settings: {w: {label: W, type: text}}": "need resources",
        }
        for extra, reason in cases.items():
            with self.assertRaises(ManifestError, msg=extra) as caught:
                load_manifest_text("name: xy\nuse_when: y\ncommands: {a: python a.py}\n" + extra)
            self.assertIn(reason, str(caught.exception))

    def test_values_are_checked_and_a_blank_one_goes_back_to_the_default(self):
        cleaned = check_values(self.specs, {"window": "1d_click", "target": "42.5", "footer": "  Q4  focus "})
        self.assertEqual(cleaned, {"window": "1d_click", "target": 42.5, "footer": "Q4 focus"})
        with self.assertRaises(SettingsError) as caught:
            check_values(self.specs, {"window": "30d_click", "target": "cheap", "other": 1})
        self.assertEqual(caught.exception.problems, ["other is not a setting of this plugin",
                                                     "Window: must be one of 1d_click, 7d_click",
                                                     "Target cost: must be a number"])
        stored = merged({"window": "1d_click", "kept_by_package": 1}, check_values(self.specs, {"window": ""}))
        self.assertEqual(stored, {"kept_by_package": 1})
        self.assertEqual(effective(self.specs, stored), {"window": "7d_click", "target": None, "footer": ""})

    def test_a_stored_value_the_plugin_no_longer_allows_falls_back_to_the_default(self):
        self.assertEqual(effective(self.specs, {"window": "28d_click", "target": 30})["window"], "7d_click")
        self.assertEqual(effective(self.specs, {"target": 30})["target"], 30)

    def test_a_run_gets_its_resources_own_id_and_settings(self):
        found = dict(handover._resource_variables({"external_id": "777", "settings": {"window": "1d_click"}}))
        self.assertEqual(found["BOB_RESOURCE_ID"], "777")
        self.assertEqual(json.loads(found["BOB_SETTINGS"]), {"window": "1d_click"})
        self.assertEqual(handover._resource_variables({}), ())


if __name__ == "__main__":
    unittest.main()
