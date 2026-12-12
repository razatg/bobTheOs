"""Google Ads changes made live in the plugin sandbox (packages/google_ads/apply): partial-safe, never resending
a change that is live, and reporting a change pending before it is sent so an unclear outcome is never lost."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from packages.google_ads.apply import creative_copy, static_variants
from packages.google_ads.apply.main import ApplyError, Report, main
from tests import test_core

ACCOUNT = "1234567890"
PROFILE = {"google_ads_customer_id": ACCOUNT}


class Reports(Report):
    """Keeps every report, so a test can see what was reported before a request was sent."""

    def __init__(self):
        super().__init__(None)
        self.written = []

    def write(self, receipts, complete=False, summary=""):
        self.written.append([dict(item) for item in receipts])


class CreativeCopyApplyTests(unittest.TestCase):
    fixture = test_core.TestCreativeCopyApply

    def run_apply(self, changes, rows, texts, prior=None, **failures):
        for change, text in zip(changes, texts):
            change["suggested_text"] = text
        plan = {"customer_id": ACCOUNT, "changes": changes, **({"apply_results": prior} if prior else {})}
        client = self.fixture.FakeClient(rows, **failures)
        report = Reports()
        receipts, complete, _ = creative_copy.apply(client, plan, PROFILE, report)
        return receipts, complete, client, report

    def change(self, *args):
        return self.fixture._change(*args)

    def row(self, *args):
        return self.fixture._row(*args)

    def statuses(self, receipts):
        return [r["status"] for r in receipts]

    def test_several_ads_are_updated_once_each_in_one_partial_failure_batch(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Old headline", ""),
                   self.change(2, 10, 200, 502, "DESCRIPTION", "Old description", ""),
                   self.change(3, 20, 300, 503, "HEADLINE", "Other headline", "")]
        rows = [self.row(10, 100, ["Old headline", "Distractor"], ["Old description"]),
                self.row(10, 200, ["Old headline", "Keep headline"], ["Old description"]),
                self.row(20, 300, ["Other headline"], ["Keep description"])]
        receipts, complete, client, _ = self.run_apply(changes, rows, ["New headline", "New description.", "Better headline"])
        self.assertTrue(complete)
        self.assertTrue(any("ad_group_ad.ad.id IN (200, 300)" in q for q in client.google_ads_service.queries))
        validation, mutation = client.google_ads_service.mutate_calls
        self.assertTrue(validation.validate_only and validation.partial_failure)
        self.assertFalse(mutation.validate_only)
        self.assertEqual(len(mutation.mutate_operations), 2)
        target = {op.ad_operation.update.resource_name: op.ad_operation for op in mutation.mutate_operations}[
            "customers/1234567890/ads/200"]
        self.assertEqual([a.text for a in target.update.app_ad.headlines], ["New headline", "Keep headline"])
        self.assertEqual([a.text for a in target.update.app_ad.descriptions], ["New description."])
        self.assertEqual(self.statuses(receipts), ["replaced"] * 3)

    def test_a_google_validation_rejection_holds_back_only_that_ad(self):
        changes = [self.change(i, i * 10, i * 100, 500 + i, "HEADLINE", f"Old {i}", "") for i in (1, 2, 3)]
        rows = [self.row(i * 10, i * 100, [f"Old {i}"], [f"Description {i}"]) for i in (1, 2, 3)]
        receipts, complete, client, _ = self.run_apply(changes, rows, ["New 1", "New 2", "New 3"],
                                                       validation_error_indexes={1})
        self.assertFalse(complete)
        self.assertEqual(len(client.google_ads_service.mutate_calls[1].mutate_operations), 2)
        self.assertEqual(self.statuses(receipts), ["replaced", "failed", "replaced"])
        self.assertIn("operation 1 rejected", receipts[1]["error"])

    def test_a_rejected_operation_fails_only_its_change(self):
        changes = [self.change(i, i * 10, i * 100, 500 + i, "HEADLINE", f"Old {i}", "") for i in (1, 2)]
        rows = [self.row(i * 10, i * 100, [f"Old {i}"], [f"Description {i}"]) for i in (1, 2)]
        receipts, _, _, _ = self.run_apply(changes, rows, ["New 1", "New 2"], actual_error_indexes={0})
        self.assertEqual(self.statuses(receipts), ["failed", "replaced"])
        self.assertIn("operation 0 rejected", receipts[0]["error"])

    def test_a_retry_sends_only_changes_not_yet_live_and_keeps_earlier_receipts(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Old one", ""), self.change(2, 20, 300, 502, "HEADLINE", "Old two", "")]
        prior = [{"change_index": 1, "asset_id": "501", "ad_id": "200", "status": "replaced"},
                 {"change_index": 2, "asset_id": "502", "status": "failed", "error": "policy"}]
        receipts, complete, client, _ = self.run_apply(changes, [self.row(20, 300, ["Old two"], ["Description two"])],
                                                       ["New one", "Revised two"], prior=prior)
        self.assertTrue(complete)
        self.assertEqual(len(client.google_ads_service.mutate_calls[1].mutate_operations), 1)
        self.assertEqual([(r["change_index"], r["status"]) for r in receipts], [(1, "replaced"), (2, "replaced")])

    def test_duplicate_text_holds_back_one_ad_while_another_applies(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Old one", ""), self.change(2, 20, 300, 502, "HEADLINE", "Old two", "")]
        rows = [self.row(10, 200, ["Old one", "Keep"], ["Description one"]), self.row(20, 300, ["Old two"], ["Description two"])]
        receipts, _, client, _ = self.run_apply(changes, rows, ["Keep", "New two"])
        self.assertEqual(len(client.google_ads_service.mutate_calls[0].mutate_operations), 1)
        self.assertEqual(self.statuses(receipts), ["failed", "replaced"])
        self.assertIn("duplicate text", receipts[0]["error"])

    def test_a_change_failing_local_checks_sends_nothing(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Missing headline", "")]
        receipts, complete, client, _ = self.run_apply(changes, [self.row(10, 200, ["Different"], ["Description"])], ["New"])
        self.assertFalse(complete)
        self.assertEqual(self.statuses(receipts), ["failed"])
        self.assertEqual(client.google_ads_service.mutate_calls, [])

    def test_a_lost_mutation_answer_leaves_the_change_pending(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Old headline", "")]
        receipts, complete, client, report = self.run_apply(changes, [self.row(10, 200, ["Old headline"], ["Description"])],
                                                            ["New headline"], fail_actual=True)
        self.assertFalse(complete)
        self.assertEqual(self.statuses(receipts), ["pending"])     # Bob records it as unknown
        self.assertEqual(self.statuses(report.written[0]), ["pending"])   # reported before it was sent
        self.assertEqual(len(client.google_ads_service.mutate_calls), 2)

    def test_a_failed_validation_request_sends_nothing(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Old headline", "")]
        with self.assertRaises(ApplyError):
            self.run_apply(changes, [self.row(10, 200, ["Old headline"], ["Description"])], ["New headline"],
                           fail_validation=True)

    def test_text_over_the_limit_is_refused_before_anything_is_read(self):
        changes = [self.change(1, 10, 200, 501, "HEADLINE", "Old headline", "")]
        with self.assertRaisesRegex(ApplyError, "approve it again"):
            self.run_apply(changes, [], ["x" * 31])


def png(width, height):
    return b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + width.to_bytes(4, "big") + height.to_bytes(4, "big") + b"\0" * 8


class StaticVariantsApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "a.png").write_bytes(png(80, 60))
        (root / "manifest.json").write_text(json.dumps({"customer_id": ACCOUNT, "assets": [
            {"asset_id": "1", "campaign_id": "7", "width": 80, "height": 60, "ad_group_id": "11", "ad_id": "101",
             "duplicate_placements": [{"ad_group_id": "11", "ad_id": "101"}, {"ad_group_id": "22", "ad_id": "202"}]}]}))
        import hashlib
        digest = hashlib.sha256((root / "a.png").read_bytes()).hexdigest()
        self.plan = {"customer_id": ACCOUNT, "manifest": "/w/manifest.json",
                     "files": {"/w/manifest.json": str(root / "manifest.json"), "/w/a.png": str(root / "a.png")},
                     "changes": [{"asset_id": "1", "ad_group_id": g, "ad_id": a, "replacement_image": "/w/a.png",
                                  "image_sha256": digest, "action": "replace"} for g, a in (("11", "101"), ("22", "202"))]}
        self.images = {"101": [f"customers/{ACCOUNT}/assets/1", "customers/x/assets/9"],
                       "202": [f"customers/{ACCOUNT}/assets/1"]}
        self.ads, self.uploads = Mock(), Mock(return_value=NS(results=[NS(resource_name="customers/x/assets/new")]))

    def search(self, customer_id, query):
        ad = "101" if "ad_group.id = 11" in query else "202"
        return [NS(ad_group_ad=NS(ad=NS(id=ad, app_ad=NS(images=[NS(asset=a) for a in self.images[ad]]))))]

    def client(self):
        services = {"GoogleAdsService": NS(search=self.search), "AssetService": NS(mutate_assets=self.uploads),
                    "AdService": NS(ad_path=lambda c, a: f"customers/{c}/ads/{a}", mutate_ads=self.ads)}
        operation = lambda: NS(create=NS(image_asset=NS()), update=NS(app_ad=NS(images=[])), update_mask=Mock())
        return NS(get_service=services.__getitem__, enums=NS(MimeTypeEnum=NS(IMAGE_PNG=1)),
                  get_type=lambda name: NS(asset="") if name == "AdImageAsset" else operation())

    def test_each_placement_is_reported_pending_then_replaced(self):
        report = Reports()
        receipts, complete, _ = static_variants.apply(self.client(), self.plan, PROFILE, report)
        self.assertTrue(complete)
        self.assertEqual([r["status"] for r in receipts], ["replaced", "replaced"])
        self.assertEqual([r["status"] for r in report.written[0]], ["pending", "not_sent"])
        first = self.ads.call_args_list[0].kwargs["operations"][0]
        self.assertEqual([i.asset for i in first.update.app_ad.images], ["customers/x/assets/new", "customers/x/assets/9"])
        self.assertNotIn("data", receipts[0])

    def test_a_retry_skips_placements_already_live(self):
        done = {"status": "replaced", "plan_key": static_variants.change_key(self.plan["changes"][0])}
        self.assertEqual(static_variants.pending_changes(dict(self.plan, apply_results=[done])), [self.plan["changes"][1]])
        receipts, complete, _ = static_variants.apply(self.client(), dict(self.plan, apply_results=[done]), PROFILE, Reports())
        self.assertTrue(complete)
        self.assertEqual(self.uploads.call_count, 1)

    def test_an_image_changed_after_approval_is_refused(self):
        Path(self.plan["files"]["/w/a.png"]).write_bytes(png(80, 60) + b"edited")
        with self.assertRaisesRegex(ApplyError, "changed after approval"):
            static_variants.apply(self.client(), self.plan, PROFILE, Reports())
        self.uploads.assert_not_called()

    def test_an_ad_that_lost_its_old_image_stops_the_run_before_any_upload(self):
        self.images["202"] = ["customers/x/assets/other"]
        with self.assertRaisesRegex(ApplyError, "could not verify"):
            static_variants.apply(self.client(), self.plan, PROFILE, Reports())
        self.uploads.assert_not_called()

    def test_the_shared_ad_must_be_named_exactly(self):
        rows = [NS(ad_group_ad=NS(ad=NS(id=i, app_ad=NS(images=[NS(asset="customers/123/assets/asset-1")])))) for i in ("a1", "a2")]
        match, _ = static_variants.matching_app_ad(rows, "customers/123/assets/asset-1", "a2")
        self.assertEqual(match.ad.id, "a2")
        with self.assertRaises(ValueError):
            static_variants.matching_app_ad(rows, "customers/123/assets/asset-1", "")


class EntryPointTests(unittest.TestCase):
    def test_the_apply_folder_needs_nothing_the_plugin_sandbox_cannot_see(self):
        import ast
        allowed = set(sys.stdlib_module_names) | {"google"}
        for path in Path("packages/google_ads/apply").glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else [])
                for name in names:
                    self.assertIn(name.split(".")[0], allowed, f"{path.name} imports {name}")

    def test_the_run_reads_what_bob_hands_it_and_refuses_another_accounts_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            proposal = Path(tmp) / "plan.json"
            proposal.write_text(json.dumps({"customer_id": "999", "changes": [{}]}))
            env = {"BOB_PROPOSAL_FILE": str(proposal), "BOB_RESOURCE_ID": ACCOUNT, "BOB_RESULT_DIR": tmp}
            with patch.object(sys, "stderr"):
                self.assertEqual(main(["bid-budget"], env, client=object()), 2)
            self.assertFalse((Path(tmp) / "result.json").exists())   # nothing sent, nothing reported

    def test_the_users_sign_in_becomes_the_google_ads_client_through_the_clients_manager_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            sign_in = Path(tmp) / "sign-in.json"
            sign_in.write_text(json.dumps({"developer_token": "d", "client_id": "c", "client_secret": "s",
                                           "refresh_token": "r"}))
            loaded = Mock()
            modules = test_core.TestCreativeCopyApply()._modules(None)
            modules["google.ads.googleads.client"].GoogleAdsClient = NS(load_from_dict=loaded)
            with patch.dict(sys.modules, modules):
                from packages.google_ads.apply.main import google_client
                google_client(str(sign_in), "123-456-7890")   # the client's MCC, a client setting
            self.assertEqual(loaded.call_args.args[0], {"developer_token": "d", "client_id": "c", "client_secret": "s",
                                                        "refresh_token": "r", "login_customer_id": "1234567890",
                                                        "use_proto_plus": True})


if __name__ == "__main__":
    unittest.main()
