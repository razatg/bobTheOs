"""Creative Studio, a plugin: images from an image set or references, saved through Bob's kernel."""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

TOOLS = Path(__file__).resolve().parents[1] / "packages" / "creative_studio" / "tools"
sys.path.insert(0, str(TOOLS))

import adapt  # noqa: E402
import creative  # noqa: E402
import images  # noqa: E402

from kernel import handoff  # noqa: E402
from kernel.catalog.manifest import load_manifest_text  # noqa: E402


def png_bytes(size=(64, 64), color=(20, 150, 70)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


class CreativeStudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.given = self.root / "given"
        self.given.mkdir()
        # An image set another plugin made: one image, by its own id, with a source only it understands.
        set_dir = self.given / "set"
        set_dir.mkdir()
        (set_dir / "a1.png").write_bytes(png_bytes((80, 60)))
        self.image_set = set_dir / "image-set.json"
        self.image_set.write_text(json.dumps({
            "type": "image-set", "version": 1, "title": "LOW images",
            "source": {"plugin": "ads", "resource": "r2", "ref": "/private/manifest.json"},
            "images": [{"id": "asset-1", "file": "a1.png", "width": 80, "height": 60, "label": "LOW"}]}))
        self.guide = self.given / "DESIGN.md"
        self.guide.write_text("# Design\n\nUse a clear hero.\n")
        self.brief = self.given / "brief.json"
        self.brief.write_text(json.dumps({
            "mode": "edit", "confirmed": True, "title": "Less copy",
            "edits": [{"image_id": "asset-1", "prompt": "Use less copy."}]}))
        self.secrets = self.root / "secrets.json"
        self.secrets.write_text(json.dumps({"api_key": "secret-key"}))
        self.result = None

    def tearDown(self):
        self.tmp.cleanup()

    def env(self):
        self.result = self.root / f"result-{len(list(self.root.glob('result-*')))}"
        self.result.mkdir()
        return {"BOB_DATA_DIR": str(self.data), "BOB_INPUT_DIR": str(self.given),
                "BOB_SECRETS_FILE": str(self.secrets), "BOB_RESULT_DIR": str(self.result)}

    def _review(self, run: Path, reviews: list[dict]) -> None:
        review = self.given / "review.json"
        review.write_text(json.dumps({"reviews": reviews}))
        with patch.dict(os.environ, self.env()):
            images.create_images(SimpleNamespace(run_id=run.name, visual_review=str(review)))

    def _run(self, caller, run_id="run-test-001", review=True, new_run=None, guides=(), image_set=True, references=()):
        run = self.data / "runs" / run_id
        if new_run is None:
            new_run = not (run / "manifest.json").exists()
        args = SimpleNamespace(brief=str(self.brief), image_set=str(self.image_set) if image_set else None,
                               reference=[str(path) for path in references], guide=[str(g) for g in guides],
                               run_id=run_id, new_run=new_run, visual_review=None)
        with patch.dict(os.environ, self.env()):
            images.create_images(args, caller=caller)
        if review:
            manifest = json.loads((run / "manifest.json").read_text())
            pending = [item for item in manifest["candidates"] if item.get("review_status") == "pending"
                       and item.get("visual_review", {}).get("status") == "pending"]
            checks = {name: "passed" for name in images.VISUAL_REVIEW_CHECKS}
            self._review(run, [{"name": item["name"], "checks": checks, "issues": []} for item in pending])
        return run

    def creative(self, run: Path) -> dict:
        return json.loads((run / "creative.json").read_text())

    def test_an_edit_keeps_the_size_the_key_and_leaves_a_page_for_bob(self):
        calls = []

        def caller(api_key, model, prompt, source, ratio):
            calls.append((api_key, model, prompt, source, ratio))
            return png_bytes((160, 120)), "image/png"

        run = self._run(caller)
        output = next((run / "outputs").glob("*.png"))
        with Image.open(output) as image:
            self.assertEqual(image.size, (80, 60))
        manifest = json.loads((run / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "ready_for_review")
        self.assertNotIn("secret-key", (run / "manifest.json").read_text())
        self.assertEqual(calls[0][0:2], ("secret-key", "gemini-3.1-flash-image"))
        self.assertIn("Use less copy", calls[0][2])
        self.assertIn("visibly distinct controlled evolution", calls[0][2])
        self.assertNotIn("materially new focal idea", calls[0][2])
        self.assertTrue((run / "references" / "source-asset-1.png").is_file())
        # Bob's creative format: the output stands in for the image it was made from, and carries the set's source.
        doc = self.creative(run)
        self.assertEqual(handoff.check(doc), [])
        self.assertEqual(doc["source"]["ref"], "/private/manifest.json")
        self.assertEqual((doc["outputs"][0]["derived_from"], doc["outputs"][0]["status"]), (["asset-1"], "ready"))
        # What Bob saves: the page, its files and the creative, with a key so each run keeps its own page.
        result = json.loads((self.result / "result.json").read_text())
        self.assertEqual((result["kind"], result["title"], result["key"]), ("creative", "Less copy", "Less copy-run-te"))
        self.assertIn(f"outputs/{output.name}", result["files"])
        self.assertIn("creative.json", result["files"])
        self.assertIn(output.name, (self.result / "page.md").read_text())
        detail = (run / "details" / f"{output.stem}.md").read_text()
        request = json.loads(detail.split("## Generation request", 1)[1].split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(request["input"][0], {"type": "image", "reference": "source-asset-1.png", "mime_type": "image/png"})
        self.assertNotIn("secret-key", detail)

    def test_visual_review_is_required_and_a_failed_output_is_not_presented(self):
        run = self._run(lambda *_: (png_bytes((80, 60)), "image/png"), review=False)
        manifest = json.loads((run / "manifest.json").read_text())
        candidate = manifest["candidates"][0]
        self.assertEqual(manifest["status"], "visual_review_pending")
        self.assertNotIn(candidate["name"], (run / "index.md").read_text())
        self.assertEqual(self.creative(run)["outputs"][0]["status"], "pending")
        checks = {name: "passed" for name in images.VISUAL_REVIEW_CHECKS}
        checks["creative_transformation"] = "failed"
        self._review(run, [{"name": candidate["name"], "checks": checks, "issues": ["Not noticeable at feed size."]}])
        self.assertEqual(json.loads((run / "manifest.json").read_text())["status"], "visual_review_failed")
        self.assertEqual(self.creative(run)["outputs"][0]["status"], "rejected")
        self.assertNotIn(candidate["name"], (run / "index.md").read_text())

    def test_visual_review_rejects_an_incomplete_rubric(self):
        run = self._run(lambda *_: (png_bytes((80, 60)), "image/png"), review=False)
        name = json.loads((run / "manifest.json").read_text())["candidates"][0]["name"]
        with self.assertRaises(SystemExit):
            self._review(run, [{"name": name, "checks": {"composition": "passed"}, "issues": []}])

    def test_models_come_from_the_catalog(self):
        brief = json.loads(self.brief.read_text())
        self.brief.write_text(json.dumps({**brief, "model": "gemini-3-pro-image"}))
        called = []
        self._run(lambda _key, model, *_: (called.append(model) or png_bytes((80, 60)), "image/png"))
        self.assertEqual(called, ["gemini-3-pro-image"])
        self.brief.write_text(json.dumps({**brief, "model": "unlisted-image-model"}))
        with self.assertRaises(SystemExit):
            self._run(lambda *_: self.fail("provider must not be called"), run_id="run-test-002")

    def test_regeneration_versions_and_supersedes(self):
        run = self._run(lambda *_: (png_bytes((80, 60), (20, 30, 40)), "image/png"))
        first = (run / "outputs" / "static-asset-1-v1.png").read_bytes()
        self._run(lambda *_: (png_bytes((80, 60), (50, 60, 70)), "image/png"))
        self.assertEqual((run / "outputs" / "static-asset-1-v1.png").read_bytes(), first)
        statuses = [(o["file"], o["status"]) for o in self.creative(run)["outputs"]]
        self.assertEqual(statuses, [("outputs/static-asset-1-v1.png", "superseded"), ("outputs/static-asset-1-v2.png", "ready")])

    def test_run_creation_and_continuation_are_explicit(self):
        with self.assertRaises(SystemExit):
            self._run(lambda *_: (png_bytes((80, 60)), "image/png"), new_run=False)
        run = self._run(lambda *_: (png_bytes((80, 60), (20, 30, 40)), "image/png"), new_run=True)
        with self.assertRaises(SystemExit):
            self._run(lambda *_: (png_bytes((80, 60), (50, 60, 70)), "image/png"), new_run=True)
        self.assertEqual(len(list((run / "outputs").glob("*.png"))), 1)

    def test_a_duplicate_of_a_prior_output_is_rejected(self):
        image = png_bytes((80, 60), (20, 30, 40))
        run = self._run(lambda *_: (image, "image/png"))
        with self.assertRaises(SystemExit):
            self._run(lambda *_: (image, "image/png"))
        self.assertEqual([p.name for p in (run / "outputs").glob("*.png")], ["static-asset-1-v1.png"])

    def test_files_not_given_to_the_command_are_refused(self):
        outside = self.root / "elsewhere.json"
        outside.write_text(self.brief.read_text())
        self.brief = outside
        with self.assertRaises(SystemExit):
            self._run(lambda *_: self.fail("provider must not be called"))

    def test_without_its_key_nothing_is_generated(self):
        self.secrets.write_text("{}")
        with self.assertRaises(SystemExit):
            self._run(lambda *_: self.fail("provider must not be called"))

    def test_a_concept_needs_guidance_and_intent_then_adapts_an_approved_master(self):
        self.brief.write_text(json.dumps({
            "mode": "concept", "stage": "masters", "confirmed": True, "title": "Fresh look",
            "concepts": [{"concept_id": "c1", "image_ids": ["asset-1"], "instruction": "Simplify the layout."}]}))
        with self.assertRaises(SystemExit):    # no design guidance
            self._run(lambda *_: self.fail("provider must not be called"))
        prompts = []

        def caller(_key, _model, prompt, _source, _ratio):
            prompts.append(prompt)
            return png_bytes((1400, 1400)), "image/png"

        run = self._run(caller, run_id="run-concept-1", guides=[self.guide])
        self.assertIn("materially new focal idea", prompts[0])
        manifest = json.loads((run / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "masters_ready")
        master = manifest["candidates"][0]
        with Image.open(run / "outputs" / master["name"]) as image:
            self.assertEqual(image.size, (1200, 1200))
        self.assertEqual(self.creative(run)["outputs"][0]["status"], "pending")   # not approved for use yet
        self.brief.write_text(json.dumps({
            "mode": "concept", "stage": "adaptations", "confirmed": True,
            "adaptations": [{"master_name": master["name"], "formats": ["square", "horizontal"], "method": "python"},
                            {"master_name": master["name"], "formats": ["vertical"], "method": "ai",
                             "instruction": "Recompose for a tall placement."}]}))
        calls = []
        # The adaptation stage needs no image set: the run remembers the images' sizes.
        self._run(lambda *a: (calls.append(a) or png_bytes((1200, 1500)), "image/png"), run_id="run-concept-1",
                  image_set=False)
        self.assertEqual(len(calls), 1)
        outputs = {o["label"] + ":" + o["role"]: o for o in self.creative(run)["outputs"]}
        # 80x60 is closest to horizontal: that adaptation stands in for it; the approved master and vertical do not.
        self.assertEqual(outputs["c1:adaptation"]["status"], "ready")
        derived = {o["file"]: o["derived_from"] for o in self.creative(run)["outputs"]}
        self.assertEqual(sorted(derived.values()), [[], [], ["asset-1"]])
        self.assertEqual(self.creative(run)["outputs"][0]["status"], "ready")    # square approved the master

    def test_references_work_without_an_image_set(self):
        reference = self.given / "hero.png"
        reference.write_bytes(png_bytes((80, 60)))
        self.brief.write_text(json.dumps({"mode": "edit", "confirmed": True,
                                          "edits": [{"image_id": "hero", "prompt": "Warmer light."}]}))
        run = self._run(lambda *_: (png_bytes((80, 60)), "image/png"), image_set=False, references=[reference])
        doc = self.creative(run)
        self.assertNotIn("source", doc)
        self.assertEqual(doc["outputs"][0]["derived_from"], ["hero"])

    def test_the_command_line_and_package_yaml(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as done:
            creative.main(["create-image"])        # Bob's upload test runs it without options
        self.assertEqual(done.exception.code, 0)
        self.assertIn("--image-set", out.getvalue())
        manifest = load_manifest_text((TOOLS.parent / "package.yaml").read_text())
        self.assertEqual((manifest.accepts, manifest.produces, manifest.wiki_folder, tuple(manifest.secrets)),
                         (("image-set",), ("creative",), False, ("api_key",)))

    def test_extract_output_rejects_a_missing_image(self):
        with self.assertRaises(SystemExit):
            images._extract_output_image({"interaction": {"output_text": "no image"}})

    def test_output_is_never_stretched_across_different_ratios(self):
        with self.assertRaises(ValueError):
            adapt.normalize_generated_png(png_bytes((100, 100)), self.root / "wrong.png", (1200, 628))
        self.assertFalse((self.root / "wrong.png").exists())

    def test_gemini_accepts_jpeg_png_and_webp_sources(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps({"interaction": {"output": [{"data": base64.b64encode(png_bytes()).decode(),
                                                               "mime_type": "image/png"}]}}).encode()

        for extension, image_format, expected in (("jpg", "JPEG", "image/jpeg"), ("png", "PNG", "image/png"),
                                                  ("webp", "WEBP", "image/webp")):
            with self.subTest(format=image_format):
                source = self.root / f"source.{extension}"
                Image.new("RGB", (24, 16), (25, 100, 175)).save(source, format=image_format)
                requests = []
                image, mime = images._call_gemini("k", "gemini-3.1-flash-image", "edit", source, "3:2",
                                                  opener=lambda request, timeout: requests.append(json.loads(request.data)) or Response())
                self.assertEqual(mime, "image/png")
                self.assertEqual(requests[0]["input"][0]["mime_type"], expected)
                self.assertNotIn("mime_type", requests[0]["response_format"])


if __name__ == "__main__":
    unittest.main()
