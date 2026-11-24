"""Google Ads static images: choosing them (an image set for any creative plugin) and publishing a creative."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from kernel import handoff
from lib.bob.platform.core import render_query
from packages.google_ads.tools.performance import aggregate as performance_aggregate
from packages.google_ads.tools.static_banners import variants


def png_bytes(size=(64, 64), color=(20, 150, 70)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


class StaticImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.customer = "1234567890"
        self.wiki = self.root / "wiki" / self.customer
        self.wiki.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_static_selection_uses_label_only_for_low_mode(self):
        rows = [
            {"asset_type": "IMAGE", "asset_id": "1", "campaign_id": "c1",
             "performance_label": "LOW", "impressions": "60"},
            {"asset_type": "IMAGE", "asset_id": "2", "campaign_id": "c1",
             "performance_label": "GOOD", "impressions": "0"},
            {"asset_type": "IMAGE", "asset_id": "3", "campaign_id": "c2",
             "performance_label": "BEST", "impressions": "100"},
        ]
        def ids(selection, **selectors):
            args = SimpleNamespace(**{"selection": selection, "campaign_id": "", "asset_ids": "", **selectors})
            return [row["asset_id"] for row in variants._select_static_rows(rows, args, 50)]
        self.assertEqual(ids("low"), ["1"])
        self.assertEqual(ids("campaign", campaign_id="c1"), ["1", "2"])
        self.assertEqual(ids("assets", asset_ids="2,3"), ["2", "3"])

    def test_current_inventory_query_has_no_performance_cutoff(self):
        query = render_query("creative_image_inventory", date(2026, 10, 5), date(2026, 10, 5))
        self.assertIn("ad_group_ad_asset_view.enabled = TRUE", query)
        self.assertNotIn("metrics.impressions >=", query)
        self.assertNotIn("segments.date BETWEEN", query)

    def test_inventory_aggregation_keeps_zero_impression_image(self):
        raw = self.root / "inventory-raw.csv"
        with raw.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=[
                "customer_id", "campaign_id", "campaign_name", "ad_group_id", "ad_id",
                "asset_id", "asset_type", "image_url",
            ])
            writer.writeheader()
            writer.writerow({"customer_id": self.customer, "campaign_id": "10",
                             "campaign_name": "Campaign", "ad_group_id": "20", "ad_id": "30",
                             "asset_id": "40", "asset_type": "IMAGE", "image_url": "https://example.invalid/a.png"})
        raw.with_suffix(".meta.json").write_text(json.dumps({"query_name": "creative_image_inventory"}))
        output = self.root / "inventory-processed.csv"
        args = SimpleNamespace(grain="creative_period", source=None,
                               goal=None, input=str(raw), input_paths=None, customer=self.customer,
                               output=str(output), from_date="2026-10-05", to="2026-10-05")
        with patch.object(performance_aggregate, "load_profile", return_value={"creative_min_impressions": 50000}):
            performance_aggregate.aggregate(args)
        with output.open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["asset_id"], "40")
        self.assertEqual(rows[0]["ad_id"], "30")
        output_metadata = json.loads(output.with_suffix(".meta.json").read_text())
        self.assertEqual(output_metadata["source_query"], "creative_image_inventory")

    def test_creative_aggregation_rejects_source_metadata_conflict(self):
        raw = self.root / "inventory-raw.csv"
        raw.write_text("customer_id,campaign_id,asset_id\n1234567890,1,2\n")
        raw.with_suffix(".meta.json").write_text(json.dumps({"query_name": "creative_image_inventory"}))
        args = SimpleNamespace(grain="creative_period", source="creative_image_period",
                               goal=None, input=str(raw), input_paths=None, customer=self.customer,
                               output=str(self.root / "processed.csv"), from_date=None, to=None)
        with patch.object(performance_aggregate, "load_profile", return_value={}):
            with self.assertRaises(SystemExit):
                performance_aggregate.aggregate(args)

    def test_apply_match_requires_exact_ad_when_asset_is_shared(self):
        def row(ad_id):
            image = SimpleNamespace(asset="customers/123/assets/asset-1")
            ad = SimpleNamespace(ad=SimpleNamespace(id=ad_id, app_ad=SimpleNamespace(images=[image])))
            return SimpleNamespace(ad_group_ad=ad)
        rows = [row("a1"), row("a2")]
        match, _ = variants._matching_app_ad(rows, "customers/123/assets/asset-1", "a2")
        self.assertEqual(match.ad.id, "a2")
        with self.assertRaises(ValueError):
            variants._matching_app_ad(rows, "customers/123/assets/asset-1", "")

    def test_campaign_preparation_keeps_good_and_low_images_in_separate_inventory(self):
        source_dir = self.root / "arbitrary-output-location"
        source_dir.mkdir()
        source = source_dir / f"{self.customer}_2026-10-05_2026-10-05_image_inventory.csv"
        fields = ["customer_id", "campaign_id", "campaign_name", "ad_group_id",
                  "ad_group_name", "ad_id", "asset_id", "asset_type", "performance_label",
                  "image_width", "image_height", "impressions", "image_url"]
        with source.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for asset_id, label in (("1", "LOW"), ("2", "GOOD")):
                writer.writerow({"customer_id": self.customer, "campaign_id": "c1",
                                 "campaign_name": "Campaign", "ad_group_id": "g1", "ad_id": asset_id,
                                 "asset_id": asset_id, "asset_type": "IMAGE",
                                 "performance_label": label, "image_width": 80,
                                 "image_height": 60, "impressions": 0})
        source.with_suffix(".meta.json").write_text(json.dumps({
            "source_query": "creative_image_inventory", "grain": "creative_period",
            "customer_id": self.customer,
        }))
        args = SimpleNamespace(selection="campaign", campaign_id="c1", asset_ids="",
                               customer=self.customer, input=str(source), min_impressions=None)
        with patch.object(variants, "load_profile", return_value={"creative_min_impressions": 50000}), \
             patch.object(variants, "account_wiki_dir", lambda _: self.wiki):
            variants.suggest_static_variants(args)
        manifests = list((self.wiki / "design" / "creative-sources").glob("*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        prepared = json.loads(manifests[0].read_text())
        self.assertEqual(prepared["selection"], "campaign")
        self.assertEqual({item["asset_id"] for item in prepared["assets"]}, {"1", "2"})
        self.assertEqual(prepared["generation_route"], "concept")
        self.assertEqual(prepared["generation_contract"]["route"], "concept")
        self.assertIn("one 1200x1200 master per agreed concept", prepared["generation_contract"]["output_size_rule"])
        self.assertNotIn("native dimensions", prepared["generation_contract"]["output_size_rule"])

    def test_campaign_preparation_rejects_non_inventory_source_metadata(self):
        source_dir = self.root / "arbitrary-output-location"
        source_dir.mkdir()
        source = source_dir / "processed.csv"
        source.write_text("customer_id,campaign_id,asset_id,asset_type\n1234567890,c1,1,IMAGE\n")
        source.with_suffix(".meta.json").write_text(json.dumps({
            "source_query": "creative_image_period", "grain": "creative_period",
            "customer_id": self.customer,
        }))
        args = SimpleNamespace(selection="campaign", campaign_id="c1", asset_ids="",
                               customer=self.customer, input=str(source), min_impressions=None)
        with self.assertRaises(SystemExit):
            variants.suggest_static_variants(args)

    def test_partial_apply_retry_skips_placements_already_replaced(self):
        first = {"asset_id": "1", "ad_group_id": "10", "ad_id": "100",
                 "replacement_image": "/tmp/first.png", "action": "replace"}
        second = {"asset_id": "1", "ad_group_id": "20", "ad_id": "200",
                  "replacement_image": "/tmp/first.png", "action": "replace"}
        plan_path = self.root / "apply-plan.yaml"
        plan_path.write_text(json.dumps({
            "applied": False,
            "changes": [first, second],
            "apply_results": [{"status": "replaced", "plan_key": variants._apply_change_key(first)}],
        }))
        _plan, pending, _path = variants._load_static_variant_apply_changes(
            SimpleNamespace(plan=str(plan_path))
        )
        self.assertEqual(pending, [second])

    def test_preparation_writes_an_image_set_any_creative_plugin_can_take(self):
        run_dir = self.wiki / "design" / "creative-sources" / "abc"
        run_dir.mkdir(parents=True)
        (run_dir / "1.png").write_bytes(png_bytes((80, 60)))
        manifest = {"selection": "low", "period": {"start": "2026-11-01", "end": "2026-11-15"},
                    "generation_contract": {"route": "low_edit", "output_size_rule": "same size"},
                    "assets": [{"asset_id": "1", "local_path": str(run_dir / "1.png"), "download_status": "downloaded",
                                "width": 80, "height": 60, "campaign_name": "Campaign", "ad_group_name": "Group"},
                               {"asset_id": "2", "local_path": "", "download_status": "no_url"}]}
        with patch.dict("os.environ", {"BOB_ENGINEERED_SOURCES": json.dumps({"google-ads": "acct-1"})}):
            path = variants._write_image_set(run_dir, run_dir / "manifest.json", manifest)
        doc = handoff.read(path)
        self.assertEqual(doc["source"], {"plugin": "google-ads", "resource": "acct-1", "ref": str(run_dir / "manifest.json")})
        self.assertEqual([(i["id"], i["file"], i["label"]) for i in doc["images"]], [("1", "1.png", "LOW")])
        self.assertNotIn("ad_group_id", json.dumps(doc))      # placements stay in Google Ads' own record

    def _creative(self, outputs, source=None):
        sources = self.wiki / "design" / "creative-sources" / "abc"
        sources.mkdir(parents=True, exist_ok=True)
        (sources / "manifest.json").write_text(json.dumps({"customer_id": self.customer, "assets": [
            {"asset_id": "1", "ad_group_id": "11", "ad_id": "101",
             "duplicate_placements": [{"ad_group_id": "11", "ad_id": "101"}, {"ad_group_id": "22", "ad_id": "202"}]},
            {"asset_id": "2"}]}))
        page = self.root / "wiki" / "client" / "creatives" / "2026-11-24-run.files"
        (page / "outputs").mkdir(parents=True)
        (page / "outputs" / "a.png").write_bytes(png_bytes((80, 60)))
        path = page / "creative.json"
        path.write_text(json.dumps({"type": "creative", "version": 1, "run_id": "run-1",
                                    "source": source or {"plugin": "google-ads", "resource": "acct-1",
                                                         "ref": str(sources / "manifest.json")},
                                    "outputs": outputs}))
        return path, sources

    def test_publishing_takes_ready_outputs_into_every_placement_of_their_images(self):
        path, sources = self._creative([
            {"file": "outputs/a.png", "derived_from": ["1"], "status": "ready"},
            {"file": "outputs/a.png", "derived_from": ["1"], "status": "pending"},
            {"file": "outputs/a.png", "derived_from": ["2"], "status": "ready"}])
        plan = __import__("yaml").safe_load(variants.creative_plan(path).read_text())
        self.assertEqual({(c["ad_group_id"], c["ad_id"]) for c in plan["changes"]}, {("11", "101"), ("22", "202")})
        self.assertTrue(plan["changes"][0]["replacement_image"].endswith("outputs/a.png"))
        self.assertEqual(plan["blocked_candidates"][0]["asset_id"], "2")   # no placement to replace
        self.assertEqual(Path(plan["manifest"]), sources / "manifest.json")
        output = StringIO()
        with patch.object(variants, "_require_write_permission"), redirect_stdout(output):
            variants.static_variants_apply(SimpleNamespace(creative=str(path), plan=None))
        self.assertIn("cannot publish", output.getvalue())

    def test_a_creative_not_made_from_this_accounts_images_cannot_be_published(self):
        path, _ = self._creative([{"file": "outputs/a.png", "derived_from": ["hero"], "status": "ready"}],
                                 source={"plugin": "someone-else", "ref": "x"})
        with self.assertRaises(SystemExit):
            variants.creative_plan(path)


if __name__ == "__main__":
    unittest.main()
