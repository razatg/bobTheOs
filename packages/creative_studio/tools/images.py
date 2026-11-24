"""Images from a brief: edits of given images, new concept masters, and adaptations of an approved master.

The images come from an image set another plugin handed over (Bob's `image-set` format) or from
reference files. A run lives in this plugin's folder; after each step it leaves its page, files and a
`creative.json` (Bob's `creative` format) for Bob to save to the wiki. It never publishes anything.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import yaml

from adapt import TARGET_FORMATS, adapt_master_png, normalize_generated_png
from common import die, input_file, leave_result, now, provider_key, read_json, run_root

GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
MAX_REPLACEMENTS = 20
MAX_SOURCE_BYTES = 10_000_000
MAX_OUTPUT_BYTES = 10_000_000
VISUAL_REVIEW_CHECKS = (
    "brief_fidelity",
    "copy_accuracy",
    "brand_fidelity",
    "creative_transformation",
    "composition",
    "visual_integrity",
    "design_guidance",
)


def _image_prompt(*parts: str) -> str:
    return "\n\n".join(str(part).strip() for part in parts if str(part).strip())


def _now() -> str:
    return now()


def _read_json(path: Path, label: str) -> dict[str, Any]:
    return read_json(path, label)


def _provider_config() -> dict[str, str]:
    return {"provider": "gemini", "api_key": provider_key()}


def _image_model(brief: dict[str, Any]) -> str:
    try:
        catalog = yaml.safe_load(Path(__file__).with_name("models.yaml").read_text())
    except (OSError, ValueError, yaml.YAMLError) as exc:
        die(f"creative model catalog unavailable: {exc}")
    if not isinstance(catalog, dict) or catalog.get("version") != 1:
        die("unsupported creative model catalog version")
    image = catalog.get("image")
    if not isinstance(image, dict) or not isinstance(image.get("allowed"), list):
        die("creative model catalog has no image allowlist")
    allowed = image["allowed"]
    default = image.get("default")
    if not allowed or default not in allowed or any(not isinstance(value, str) for value in allowed):
        die("creative model catalog has an invalid image default or allowlist")
    model = str(brief.get("model") or default)
    if model not in allowed:
        die(f"image model is not approved in creative model catalog v1: {model}")
    return model


def _mime_for(path: Path) -> str:
    header = path.read_bytes()[:16]
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    die(f"unsupported source image: {path}")


def _source_dimensions(path: Path) -> tuple[int, int]:
    try:
        from PIL import Image
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            return image.size
    except (ImportError, OSError, ValueError) as exc:
        die(f"could not validate source image {path}: {exc}")


def _aspect_ratio(width: int, height: int) -> str:
    ratio = width / height
    choices = {
        "1:1": 1.0,
        "4:5": 0.8,
        "3:4": 0.75,
        "2:3": 2 / 3,
        "9:16": 9 / 16,
        "16:9": 16 / 9,
        "3:2": 1.5,
        "4:3": 4 / 3,
        "5:4": 1.25,
        "21:9": 21 / 9,
    }
    return min(choices, key=lambda name: abs(choices[name] - ratio))


def _extract_output_image(payload: Any) -> tuple[bytes, str]:
    candidates: list[tuple[str, str]] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            data = value.get("data")
            mime = value.get("mime_type") or value.get("mimeType") or ""
            if isinstance(data, str) and str(mime).startswith("image/"):
                candidates.append((data, str(mime)))
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(payload)
    if not candidates:
        die("Gemini returned no image")
    try:
        image = base64.b64decode(candidates[0][0], validate=True)
    except ValueError as exc:
        die(f"Gemini returned invalid image data: {exc}")
    if not image or len(image) > MAX_OUTPUT_BYTES:
        die("Gemini returned an empty or oversized image")
    return image, candidates[0][1]


def _call_gemini(
    api_key: str,
    model: str,
    prompt: str,
    source_path: Path | list[Path],
    aspect_ratio: str,
    opener: Callable[..., Any] = urlopen,
) -> tuple[bytes, str]:
    source_paths = source_path if isinstance(source_path, list) else [source_path]
    image_inputs = []
    for path in source_paths:
        source = path.read_bytes()
        if len(source) > MAX_SOURCE_BYTES:
            die(f"source image exceeds {MAX_SOURCE_BYTES // 1_000_000} MB: {path}")
        image_inputs.append({
            "type": "image",
            "mime_type": _mime_for(path),
            "data": base64.b64encode(source).decode(),
        })
    body = json.dumps({
        "model": model,
        "input": [*image_inputs, {"type": "text", "text": prompt}],
        # Let Gemini choose any supported response MIME for this model. The
        # output is decoded and normalized to the artifact format below.
        "response_format": {"type": "image", "aspect_ratio": aspect_ratio},
    }).encode()
    request = Request(
        GEMINI_INTERACTIONS_URL,
        data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with opener(request, timeout=120) as response:
            payload = json.loads(response.read().decode())
    except HTTPError as exc:
        detail = exc.read(2048).decode(errors="replace")
        die(f"Gemini image generation failed ({exc.code}): {detail}")
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        die(f"Gemini image generation failed: {exc}")
    return _extract_output_image(payload)


def _save_exact_png(image_bytes: bytes, output: Path, width: int, height: int) -> dict[str, Any]:
    try:
        return normalize_generated_png(image_bytes, output, (width, height))
    except ValueError as exc:
        die(str(exc))


def _images(image_set: Path | None, references: list[Path]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Every image this run may use, by id: an image set's images, then reference files (id: file name)."""
    found: dict[str, dict[str, Any]] = {}
    source: dict[str, Any] = {}
    if image_set:
        doc = read_json(image_set, "image set")
        if doc.get("type") != "image-set" or not isinstance(doc.get("images"), list):
            die("--image-set must be an image-set file")
        source = doc.get("source") if isinstance(doc.get("source"), dict) else {}
        for image in doc["images"]:
            if not isinstance(image, dict) or not str(image.get("id", "")).strip():
                die("every image in the image set needs an id")
            path = input_file(str(image_set.parent / str(image.get("file", ""))), f"image {image['id']}")
            found[str(image["id"])] = {**image, "id": str(image["id"]), "path": path}
    for path in references:
        width, height = _source_dimensions(path)
        found.setdefault(path.stem, {"id": path.stem, "path": path, "width": width, "height": height, "label": "reference"})
    return found, source


def _next_output_name(outputs: Path, asset_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "-", asset_id).strip("-") or "asset"
    versions = []
    for path in outputs.glob(f"static-{safe_id}-v*.png"):
        match = re.search(r"-v(\d+)\.png$", path.name)
        if match:
            versions.append(int(match.group(1)))
    return f"static-{safe_id}-v{max(versions, default=0) + 1}.png"


def _safe_label(value: str, fallback: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-") or fallback


def _next_master_name(outputs: Path, concept_id: str) -> str:
    safe_id = _safe_label(concept_id, "concept")
    versions = []
    for path in outputs.glob(f"master-{safe_id}-v*.png"):
        match = re.search(r"-v(\d+)\.png$", path.name)
        if match:
            versions.append(int(match.group(1)))
    return f"master-{safe_id}-v{max(versions, default=0) + 1}.png"


def _next_adaptation_name(outputs: Path, concept_id: str, format_name: str) -> str:
    safe_id = _safe_label(concept_id, "concept")
    versions = []
    for path in outputs.glob(f"adapt-{safe_id}-{format_name}-v*.png"):
        match = re.search(r"-v(\d+)\.png$", path.name)
        if match:
            versions.append(int(match.group(1)))
    return f"adapt-{safe_id}-{format_name}-v{max(versions, default=0) + 1}.png"


def _index_title(manifest: dict[str, Any]) -> str:
    return str(manifest.get("title") or "").strip() or f"Creative run {manifest['run_id']}"


def _generation_request(
    model: str,
    prompt: str,
    sources: Path | list[Path],
    aspect_ratio: str,
) -> dict[str, Any]:
    source_paths = sources if isinstance(sources, list) else [sources]
    image_inputs = [
        {
            "type": "image",
            "reference": path.name,
            "mime_type": _mime_for(path),
        }
        for path in source_paths
    ]
    return {
        "model": model,
        "input": [*image_inputs, {"type": "text", "text": prompt}],
        "response_format": {"type": "image", "aspect_ratio": aspect_ratio},
    }


def _candidate_label(candidate: dict[str, Any]) -> str:
    return str(
        candidate.get("concept_id")
        or candidate.get("asset_id")
        or candidate.get("format")
        or "Creative output"
    )


def _visual_review_status(candidate: dict[str, Any]) -> str:
    review = candidate.get("visual_review")
    return str(review.get("status", "pending")) if isinstance(review, dict) else "pending"


def _write_visual_review_detail(run_dir: Path, candidate: dict[str, Any]) -> None:
    detail_page = candidate.get("detail_page")
    if not detail_page:
        return
    path = run_dir / str(detail_page)
    if not path.is_file():
        return
    text = re.sub(
        r"\n<!-- visual-review:start -->.*?<!-- visual-review:end -->\n?",
        "\n",
        path.read_text(),
        flags=re.DOTALL,
    ).rstrip()
    review = candidate.get("visual_review", {"status": "pending"})
    block = (
        "\n\n<!-- visual-review:start -->\n"
        "## Visual review\n\n"
        "```json\n"
        f"{json.dumps(review, indent=2, ensure_ascii=False)}\n"
        "```\n"
        "<!-- visual-review:end -->\n"
    )
    path.write_text(text + block)


def _write_candidate_details(run_dir: Path, candidates: list[dict[str, Any]]) -> None:
    details = run_dir / "details"
    details.mkdir(exist_ok=True)
    for candidate in candidates:
        detail_name = f"{Path(str(candidate['name'])).stem}.md"
        detail_path = details / detail_name
        label = _candidate_label(candidate)
        source_names = candidate.get("source_references") or (
            [candidate["source_reference"]] if candidate.get("source_reference") else []
        )
        lines = [
            f"# {label}",
            "",
            "Review-only output; nothing has been published.",
            "",
        ]
        for source_name in source_names:
            lines += [
                "## Source",
                "",
                f"![Source {label}](../references/{source_name})",
                "",
            ]
        lines += [
            "## Output",
            "",
            f"![Output {label}](../outputs/{candidate['name']})",
            "",
        ]
        production = candidate.pop("_production_record", None)
        request = candidate.pop("_generation_request", None)
        if production:
            lines += [
                "## Production method",
                "",
                "```json",
                json.dumps(production, indent=2, ensure_ascii=False),
                "```",
                "",
            ]
        if request:
            lines += [
                "## Generation request",
                "",
                "The API key and encoded image bytes are intentionally omitted.",
                "",
                "```json",
                json.dumps(request, indent=2, ensure_ascii=False),
                "```",
                "",
            ]
        else:
            lines += [
                "## Generation request",
                "",
                "No AI prompt was used; the production method above records the deterministic tool/script.",
                "",
            ]
        detail_path.write_text("\n".join(lines))
        candidate["detail_page"] = str(detail_path.relative_to(run_dir))
        _write_visual_review_detail(run_dir, candidate)


def _write_run_index(path: Path, title: str, candidates: list[dict[str, Any]]) -> None:
    lines = [
        f"# {title}",
        "",
        "Review-only outputs; nothing has been published.",
        "",
    ]
    visible = [
        item for item in candidates
        if item.get("review_status") != "superseded"
        and _visual_review_status(item) == "passed"
    ]
    masters = [item for item in visible if item.get("candidate_type") == "master"]
    low = [item for item in visible if item.get("candidate_type") == "edit"]
    adaptations = [item for item in visible if item.get("candidate_type") == "adaptation"]
    for title, items in (
        ("Edits", low),
        ("Master concepts", masters),
        ("Approved adaptations", adaptations),
    ):
        if not items:
            continue
        lines += [f"## {title}", ""]
        for item in items:
            label = _candidate_label(item)
            source_names = item.get("source_references") or (
                [item["source_reference"]] if item.get("source_reference") else []
            )
            for source_name in source_names[:3]:
                lines += [f"### {label} · source", f"![Source {label}](references/{source_name})", ""]
            lines += [
                f"### {label} · {item.get('format', 'output')}",
                f"![{item['name']}](outputs/{item['name']})",
            ]
            if item.get("detail_page"):
                method = str(item.get("production_method") or "unknown").replace("_", " ")
                lines.append(
                    f"Production: {method} · [View generation details]({item['detail_page']}) · "
                    "Technical checks passed · Visual review passed"
                )
            else:
                lines.append("Technical checks passed · Visual review passed")
            lines.append("")
    path.write_text("\n".join(lines) + "\n")


def _generate_one(
    replacement: dict[str, Any],
    image: dict[str, Any],
    provider: dict[str, str],
    references: Path,
    outputs: Path,
    caller: Callable[..., tuple[bytes, str]],
    model: str,
) -> dict[str, Any]:
    asset_id = str(image["id"])
    source = Path(image["path"])
    width, height = _source_dimensions(source)
    reference = references / f"source-{_safe_label(asset_id, 'image')}{source.suffix.lower()}"
    if not reference.exists():
        shutil.copy2(source, reference)
    prompt = str(replacement.get("prompt", "")).strip()
    if not prompt:
        die(f"the brief is missing a prompt for image {asset_id}")
    full_prompt = _image_prompt(
        f"Create one review-only {width}x{height} ad from the supplied reference. "
        "Preserve its proposition, approved copy, branding, native dimensions, key subject, and "
        "broad composition, but create a visibly distinct controlled evolution. The requested "
        "improvement must be obvious at normal feed size; do not reproduce the source layout or "
        "styling pixel-for-pixel. Do not invent copy, claims, prices, offers, logos, or legal text.",
        prompt,
    )
    aspect_ratio = _aspect_ratio(width, height)
    image_bytes, returned_mime = caller(
        provider["api_key"], model, full_prompt, reference, aspect_ratio
    )
    output_name = _next_output_name(outputs, asset_id)
    output = outputs / output_name
    qa = _save_exact_png(image_bytes, output, width, height)
    return {
        "name": output_name,
        "candidate_type": "edit",
        "format": "source dimensions",
        "asset_id": asset_id,
        "derived_from": [asset_id],
        "source_reference": str(reference.name),
        "output": str(output.relative_to(outputs.parent)),
        "provider_mime": returned_mime,
        "model": model,
        "qa": qa,
        "visual_review": {"status": "pending"},
        "review_status": "pending",
        "published": False,
        "production_method": "gemini_generation",
        "_production_record": {
            "method": "ai_generation",
            "provider": "gemini",
            "model": model,
            "prompt_used": True,
        },
        "_generation_request": _generation_request(
            model, full_prompt, reference, aspect_ratio
        ),
    }


def _copy_concept_references(
    concept: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    references: Path,
) -> tuple[list[str], list[Path], list[dict[str, Any]]]:
    source_ids = concept.get("image_ids") or []
    if not isinstance(source_ids, list) or not source_ids:
        die("each concept must contain image_ids")
    normalized = [str(value) for value in source_ids]
    if len(normalized) != len(set(normalized)):
        die("concept image_ids must be unique")
    source_paths: list[Path] = []
    selected_assets: list[dict[str, Any]] = []
    reference_names: list[str] = []
    for asset_id in normalized:
        asset = assets.get(asset_id)
        if not asset:
            die(f"concept image {asset_id} was not given to this run")
        source = Path(asset["path"])
        suffix = source.suffix.lower() or ".png"
        reference = references / f"source-{_safe_label(asset_id, 'asset')}{suffix}"
        if not reference.exists():
            shutil.copy2(source, reference)
        source_paths.append(reference)
        selected_assets.append(asset)
        reference_names.append(reference.name)
    return reference_names, source_paths, selected_assets


def _generate_master(
    concept: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    provider: dict[str, str],
    references: Path,
    outputs: Path,
    caller: Callable[..., tuple[bytes, str]],
    model: str,
) -> dict[str, Any]:
    concept_id = _safe_label(str(concept.get("concept_id", "")), "")
    if not concept_id:
        die("each concept must contain a concept_id")
    reference_names, source_paths, selected_assets = _copy_concept_references(
        concept, assets, references
    )
    instruction = str(concept.get("instruction") or concept.get("prompt") or "").strip()
    if not instruction:
        die(f"concept {concept_id} requires a concise generation instruction")
    prompt = _image_prompt(
        "Create one review-only 1200x1200 square ad using the supplied images for brand, product, "
        "and factual reference. Follow only explicit hard constraints and exact approved copy "
        "literally; treat other creative direction as an objective. Unless the instruction explicitly "
        "requests a close adaptation, develop a materially new focal idea, composition, subject "
        "arrangement, framing, and reading path rather than reusing a reference layout. Keep specified "
        "copy legible and requested brand and product roles accurate. Do not invent copy, claims, "
        "offers, logos, or legal text.",
        instruction,
    )
    image_bytes, returned_mime = caller(
        provider["api_key"], model, prompt, source_paths, "1:1"
    )
    output_name = _next_master_name(outputs, concept_id)
    output = outputs / output_name
    qa = _save_exact_png(image_bytes, output, *TARGET_FORMATS["square"])
    return {
        "name": output_name,
        "candidate_type": "master",
        "concept_id": concept_id,
        "format": "square master",
        "source_asset_ids": [str(asset["id"]) for asset in selected_assets],
        "source_references": reference_names,
        "output": str(output.relative_to(outputs.parent)),
        "provider_mime": returned_mime,
        "model": model,
        "derived_from": [],
        "approved_for_adaptation": False,
        "qa": qa,
        "visual_review": {"status": "pending"},
        "review_status": "pending",
        "published": False,
        "production_method": "gemini_generation",
        "_production_record": {
            "method": "ai_generation",
            "provider": "gemini",
            "model": model,
            "prompt_used": True,
        },
        "_generation_request": _generation_request(
            model, prompt, source_paths, "1:1"
        ),
    }


def _asset_format(asset: dict[str, Any]) -> str:
    width = int(asset.get("width") or asset.get("image_width") or 0)
    height = int(asset.get("height") or asset.get("image_height") or 0)
    if not width or not height:
        return ""
    ratio = width / height
    return min(TARGET_FORMATS, key=lambda name: abs(
        TARGET_FORMATS[name][0] / TARGET_FORMATS[name][1] - ratio
    ))


def _same_format(source_ids: list[str], assets: dict[str, dict[str, Any]], format_name: str) -> list[str]:
    """The master's source images an adaptation in this format can stand in for."""
    return [asset_id for asset_id in source_ids if assets.get(asset_id) and _asset_format(assets[asset_id]) == format_name]


def _adapt_master(
    request: dict[str, Any],
    master: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    outputs: Path,
    provider: dict[str, str] | None,
    model: str,
    caller: Callable[..., tuple[bytes, str]],
) -> list[dict[str, Any]]:
    formats = request.get("formats") or []
    if not isinstance(formats, list) or not formats:
        die("each adaptation request must contain formats")
    unknown = {str(value) for value in formats} - set(TARGET_FORMATS)
    if unknown:
        die("unsupported adaptation formats: " + ", ".join(sorted(unknown)))
    method = str(request.get("method") or "python")
    if method not in {"python", "ai"}:
        die("adaptation method must be python or ai")
    if method == "ai" and not provider:
        die("AI adaptation requires the configured creative provider")
    source_ids = [str(value) for value in master.get("source_asset_ids", [])]
    source = outputs / str(master["name"])
    if not source.is_file():
        die(f"approved master output is missing: {source.name}")
    created: list[dict[str, Any]] = []
    for format_name in dict.fromkeys(str(value) for value in formats):
        targets = _same_format(source_ids, assets, format_name)
        if format_name == "square":
            master["approved_for_adaptation"] = True
            master["derived_from"] = targets
            continue
        output_name = _next_adaptation_name(outputs, str(master.get("concept_id", "concept")), format_name)
        output = outputs / output_name
        provider_mime = ""
        if method == "ai":
            target_width, target_height = TARGET_FORMATS[format_name]
            prompt = _image_prompt(
                f"Recompose the approved master as a {format_name} {target_width}x{target_height} advertising image. "
                "Preserve its concept, proposition, subjects, branding, copy, and legal meaning. "
                "Adapt the layout for the new ratio rather than stretching or blindly cropping it. "
                "Do not add unrequested copy, claims, offers, logos, or legal text.",
                str(request.get("instruction") or ""),
            )
            image_bytes, provider_mime = caller(
                provider["api_key"], model, prompt, source, _aspect_ratio(target_width, target_height)
            )
            qa = _save_exact_png(image_bytes, output, target_width, target_height)
            qa["adaptation_method"] = "ai_recomposition"
            generation_request = _generation_request(
                model, prompt, source, _aspect_ratio(target_width, target_height)
            )
            production_method = "gemini_recomposition"
            production_record = {
                "method": "ai_recomposition",
                "provider": "gemini",
                "model": model,
                "prompt_used": True,
                "source": source.name,
                "target": {
                    "format": format_name,
                    "width": target_width,
                    "height": target_height,
                },
            }
        else:
            try:
                qa = adapt_master_png(source, output, TARGET_FORMATS[format_name])
            except ValueError as exc:
                die(str(exc))
            generation_request = None
            target_width, target_height = TARGET_FORMATS[format_name]
            production_method = "python_adaptation"
            production_record = {
                "method": "deterministic_python_adaptation",
                "tool": "adapt_master_png",
                "prompt_used": False,
                "source": source.name,
                "target": {
                    "format": format_name,
                    "width": target_width,
                    "height": target_height,
                },
            }
        created.append({
            "name": output_name,
            "candidate_type": "adaptation",
            "concept_id": master.get("concept_id", ""),
            "format": format_name,
            "master_name": master["name"],
            "source_asset_ids": source_ids,
            "source_references": master.get("source_references", []),
            "derived_from": targets,
            "output": str(output.relative_to(outputs.parent)),
            "provider_mime": provider_mime,
            "model": model if method == "ai" else "deterministic-python",
            "qa": qa,
            "visual_review": {"status": "pending"},
            "review_status": "pending",
            "published": False,
            "production_method": production_method,
            "_production_record": production_record,
            "_generation_request": generation_request,
        })
    return created


def _generate_low_stage(
    brief: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    provider: dict[str, str],
    references: Path,
    outputs: Path,
    caller: Callable[..., tuple[bytes, str]],
    model: str,
) -> list[dict[str, Any]]:
    replacements = brief.get("edits")
    if not isinstance(replacements, list) or not replacements or len(replacements) > MAX_REPLACEMENTS:
        die(f"an edit brief must contain 1–{MAX_REPLACEMENTS} edits")
    replacement_ids = [
        str(item.get("image_id", "")) for item in replacements if isinstance(item, dict)
    ]
    if len(replacement_ids) != len(replacements) or len(set(replacement_ids)) != len(replacements):
        die("an edit brief must name each image once")
    generated = []
    for replacement, asset_id in zip(replacements, replacement_ids):
        if asset_id not in assets:
            die(f"image {asset_id} was not given to this run")
        generated.append(_generate_one(
            replacement, assets[asset_id], provider,
            references, outputs, caller, model,
        ))
    return generated


def _generate_master_stage(
    brief: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    provider: dict[str, str],
    references: Path,
    outputs: Path,
    caller: Callable[..., tuple[bytes, str]],
    model: str,
) -> list[dict[str, Any]]:
    concepts = brief.get("concepts")
    if not isinstance(concepts, list) or not concepts or len(concepts) > MAX_REPLACEMENTS:
        die(f"concept brief must contain 1–{MAX_REPLACEMENTS} concepts")
    concept_ids = [
        str(item.get("concept_id", "")) for item in concepts if isinstance(item, dict)
    ]
    if len(concept_ids) != len(concepts) or len(set(concept_ids)) != len(concepts):
        die("concept brief must name each concept once")
    return [
        _generate_master(
            concept, assets, provider, references,
            outputs, caller, model,
        )
        for concept in concepts
    ]


def _generate_adaptation_stage(
    brief: dict[str, Any],
    run_manifest: dict[str, Any],
    assets: dict[str, dict[str, Any]],
    outputs: Path,
    provider: dict[str, str] | None,
    model: str,
    caller: Callable[..., tuple[bytes, str]],
) -> list[dict[str, Any]]:
    requests = brief.get("adaptations")
    if not isinstance(requests, list) or not requests or len(requests) > MAX_REPLACEMENTS:
        die(f"adaptation brief must contain 1–{MAX_REPLACEMENTS} adaptations")
    generated = []
    for request in requests:
        if not isinstance(request, dict):
            die("each adaptation must be a JSON object")
        master_name = str(request.get("master_name", ""))
        master = next(
            (
                item for item in run_manifest["candidates"]
                if item.get("candidate_type") == "master"
                and item.get("name") == master_name
                and item.get("review_status") == "pending"
                and _visual_review_status(item) == "passed"
            ),
            None,
        )
        if not master:
            die(f"pending master is not in this creative run: {master_name}")
        generated.extend(_adapt_master(
            request, master, assets, outputs, provider, model, caller,
        ))
    return generated


def _supersede_prior_candidates(
    candidates: list[dict[str, Any]], generated: list[dict[str, Any]]
) -> None:
    regenerated_ids = {item.get("asset_id") for item in generated if item.get("asset_id")}
    regenerated_concepts = {
        (item.get("concept_id"), item.get("candidate_type"), item.get("format"))
        for item in generated if item.get("concept_id")
    }
    for existing in candidates:
        same_low = existing.get("asset_id") in regenerated_ids
        same_concept_output = (
            existing.get("concept_id"), existing.get("candidate_type"), existing.get("format")
        ) in regenerated_concepts
        if (same_low or same_concept_output) and existing.get("review_status") == "pending":
            existing["review_status"] = "superseded"


def _validated_review(item: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(item, dict):
        die("each visual review must be a JSON object")
    name = str(item.get("name", "")).strip()
    checks = item.get("checks")
    issues = item.get("issues")
    if not name or not isinstance(checks, dict) or not isinstance(issues, list):
        die("each visual review requires name, checks, and issues")
    if set(checks) != set(VISUAL_REVIEW_CHECKS):
        die("visual review checks must contain exactly: " + ", ".join(VISUAL_REVIEW_CHECKS))
    normalized_checks = {key: str(checks[key]).lower() for key in VISUAL_REVIEW_CHECKS}
    if any(value not in {"passed", "failed"} for value in normalized_checks.values()):
        die("each visual review check must be passed or failed")
    normalized_issues = [str(issue).strip() for issue in issues if str(issue).strip()]
    status = "failed" if "failed" in normalized_checks.values() else "passed"
    if status == "failed" and not normalized_issues:
        die("a failed visual review must explain at least one issue")
    if status == "passed" and normalized_issues:
        die("a passed visual review cannot contain unresolved issues")
    return name, {
        "status": status,
        "checks": normalized_checks,
        "issues": normalized_issues,
        "reviewed_at": _now(),
    }


def _output_status(item: dict[str, Any]) -> str:
    """Bob's creative format: ready means reviewed and approved to use (an edit, an adaptation, or a master
    approved for adaptation)."""
    if item.get("review_status") == "superseded":
        return "superseded"
    review = _visual_review_status(item)
    if review == "failed":
        return "rejected"
    usable = item.get("candidate_type") in {"edit", "adaptation"} or item.get("approved_for_adaptation")
    return "ready" if review == "passed" and usable else "pending"


def _write_creative(run_dir: Path, manifest: dict[str, Any]) -> None:
    outputs = []
    for item in manifest["candidates"]:
        dims = item.get("qa", {}).get("final_dimensions") or [0, 0]
        outputs.append({
            "file": f"outputs/{item['name']}", "media": "image", "width": dims[0], "height": dims[1],
            "derived_from": list(item.get("derived_from") or []),
            "role": {"edit": "edit", "master": "master", "adaptation": "adaptation"}.get(item.get("candidate_type"), "edit"),
            "status": _output_status(item), "label": _candidate_label(item),
        })
    doc = {"type": "creative", "version": 1, "run_id": manifest["run_id"], "title": _index_title(manifest),
           "outputs": outputs}
    if manifest.get("source"):
        doc["source"] = manifest["source"]
    (run_dir / "creative.json").write_text(json.dumps(doc, indent=2) + "\n")


def _publish(run_dir: Path, manifest: dict[str, Any]) -> None:
    """Write the run's page and creative.json, and leave them for Bob to save to the wiki."""
    manifest["updated_at"] = _now()
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    _write_run_index(run_dir / "index.md", _index_title(manifest), manifest["candidates"])
    _write_creative(run_dir, manifest)
    leave_result(run_dir, _index_title(manifest), f"{_index_title(manifest)}-{manifest['run_id'][:6]}")


def _record_visual_reviews(args: Any) -> None:
    run_id = str(getattr(args, "run_id", "") or "")
    run_dir = run_root(run_id)
    review_path = input_file(str(args.visual_review), "visual review")
    payload = _read_json(review_path, "visual review")
    reviews = payload.get("reviews")
    if not isinstance(reviews, list) or not reviews:
        die("visual review must contain a non-empty reviews list")
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        die(f"creative run {run_id} does not exist")
    manifest = _read_json(manifest_path, "creative run manifest")
    pending = {
        str(candidate.get("name")): candidate
        for candidate in manifest.get("candidates", [])
        if isinstance(candidate, dict)
        and candidate.get("review_status") == "pending"
        and _visual_review_status(candidate) == "pending"
    }
    validated = [_validated_review(item) for item in reviews]
    _check_coverage([name for name, _review in validated], set(pending))
    for name, review in validated:
        pending[name]["visual_review"] = review
        _write_visual_review_detail(run_dir, pending[name])
    passed = [candidate for candidate in pending.values() if _visual_review_status(candidate) == "passed"]
    manifest["status"] = _review_status(passed)
    _publish(run_dir, manifest)
    print(f"visual review passed: {len(passed)}; failed: {len(pending) - len(passed)}")


def _check_coverage(names: list[str], pending: set[str]) -> None:
    if len(names) != len(set(names)):
        die("visual review must name each candidate once")
    if set(names) != pending:
        missing, unknown = sorted(pending - set(names)), sorted(set(names) - pending)
        details = (["missing " + ", ".join(missing)] if missing else []) + (["unknown " + ", ".join(unknown)] if unknown else [])
        die("visual review must cover every pending output: " + "; ".join(details))


def _review_status(passed: list[dict[str, Any]]) -> str:
    if not passed:
        return "visual_review_failed"
    if all(candidate.get("candidate_type") == "master" for candidate in passed):
        return "masters_ready"
    if all(candidate.get("candidate_type") == "adaptation" for candidate in passed):
        return "adaptations_ready"
    return "ready_for_review"


def _check_brief(brief: dict[str, Any], guides: list[Path], images: dict[str, dict[str, Any]]) -> tuple[str, str, str]:
    """The route (edit or concept), the stage, and what the user asked for; stops on an incomplete brief."""
    if brief.get("confirmed") is not True:
        die("the brief must contain confirmed: true")
    mode = str(brief.get("mode") or "edit")
    if mode not in {"edit", "concept"}:
        die("brief mode must be edit or concept")
    stage = str(brief.get("stage") or ("edit" if mode == "edit" else "masters"))
    if (mode, stage) not in {("edit", "edit"), ("concept", "masters"), ("concept", "adaptations")}:
        die("an edit brief has the edit stage; a concept brief has masters or adaptations")
    goal = str(brief.get("user_request") or brief.get("goal") or "").strip()
    if mode == "concept" and stage == "masters":
        if not goal and not images:
            die("a concept brief needs user_request text or reference images")
        if not guides:
            die("a new concept needs the brand's design guidance: pass it with --guide (the brand guide, and "
                "what works for the target when there is one)")
    return mode, stage, goal


def _existing_run(run_dir: Path, new_run: bool) -> dict[str, Any] | None:
    """The run's manifest when continuing; refuses an accidental new or missing run."""
    manifest_path = run_dir / "manifest.json"
    existing = _read_json(manifest_path, "creative run manifest") if manifest_path.exists() else None
    if existing and new_run:
        die("creative run already exists; continue the task without --new-run")
    if not existing and not new_run:
        die("creative run does not exist; start the task with --new-run")
    return existing


def _start_run(args: Any, brief: dict[str, Any], mode: str, goal: str, source: dict[str, Any],
               guides: list[Path]) -> tuple[Path, dict[str, Any], bool]:
    run_id = str(getattr(args, "run_id", "") or brief.get("run_id") or uuid.uuid4().hex[:12])
    run_dir = run_root(run_id)
    existing = _existing_run(run_dir, bool(getattr(args, "new_run", False)))
    manifest = existing or {
        "run_id": run_id, "status": "generating", "created_at": _now(), "title": str(brief.get("title") or "").strip(),
        "source": source, "mode": mode, "goal": goal, "provider": "gemini", "models_used": [], "images": {},
        "guides": [], "candidates": [],
    }
    if manifest.get("mode") != mode or (source and manifest.get("source") and manifest["source"] != source):
        die("this creative run worked from a different image set or route; start a new run for this task")
    manifest["source"] = manifest.get("source") or source
    manifest["guides"] = list(dict.fromkeys([*manifest.get("guides", []), *(path.name for path in guides)]))
    return run_dir, manifest, bool(existing)


def create_images(args: Any, caller: Callable[..., tuple[bytes, str]] = _call_gemini) -> None:
    """Generate edits, concept masters, or adaptations of an approved master; or record a visual review."""
    if getattr(args, "visual_review", None):
        _record_visual_reviews(args)
        return
    brief, images, source, guides = _given(args)
    mode, stage, goal = _check_brief(brief, guides, images)
    run_dir, run_manifest, existing = _start_run(args, brief, mode, goal, source, guides)
    if stage == "adaptations" and not existing:
        die("adaptations require an existing creative run with an approved master")
    known = run_manifest.setdefault("images", {})
    for image_id, image in images.items():
        known[image_id] = {"width": image.get("width"), "height": image.get("height"), "label": image.get("label", "")}
    references_dir, outputs = run_dir / "references", run_dir / "outputs"
    references_dir.mkdir(parents=True, exist_ok=True)
    outputs.mkdir(parents=True, exist_ok=True)
    provider = _provider_config() if _needs_provider(stage, brief) else None
    model = _image_model(brief) if provider else ""
    briefs_dir = run_dir / "briefs"
    briefs_dir.mkdir(exist_ok=True)
    (briefs_dir / f"{uuid.uuid4().hex}.json").write_text(json.dumps(brief, indent=2))
    (run_dir / "manifest.json").write_text(json.dumps(run_manifest, indent=2) + "\n")
    generated = _generate(stage, brief, images, known, run_manifest, provider, references_dir, outputs, caller, model)
    _record_outputs(run_dir, run_manifest, generated, model)


def _given(args: Any) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any], list[Path]]:
    """The brief, the images (from an image set and references), the set's source and the guidance files."""
    if not getattr(args, "brief", None):
        die("create-image needs --brief (and --image-set or --reference for the images to work from)")
    brief = _read_json(input_file(str(args.brief), "brief"), "brief")
    image_set = input_file(str(args.image_set), "image set") if getattr(args, "image_set", None) else None
    references = [input_file(str(value), "reference image") for value in getattr(args, "reference", None) or []]
    guides = [input_file(str(value), "design guidance") for value in getattr(args, "guide", None) or []]
    images, source = _images(image_set, references)
    return brief, images, source, guides


def _needs_provider(stage: str, brief: dict[str, Any]) -> bool:
    requests = brief.get("adaptations") if stage == "adaptations" else []
    needs_ai = isinstance(requests, list) and any(
        isinstance(item, dict) and str(item.get("method") or "python") == "ai" for item in requests)
    return stage in {"edit", "masters"} or needs_ai


def _record_outputs(run_dir: Path, run_manifest: dict[str, Any], generated: list[dict[str, Any]], model: str) -> None:
    outputs = run_dir / "outputs"
    hashes = [item["qa"]["sha256"] for item in generated]
    previous = {str(item.get("qa", {}).get("sha256", "")) for item in run_manifest["candidates"] if isinstance(item, dict)}
    if len(hashes) != len(set(hashes)) or any(value in previous for value in hashes):
        _discard(generated, outputs, run_dir, run_manifest)
        die("duplicate generated outputs detected; the run was not presented")
    _write_candidate_details(run_dir, generated)
    _supersede_prior_candidates(run_manifest["candidates"], generated)
    run_manifest["candidates"].extend(generated)
    if model:
        run_manifest["models_used"] = list(dict.fromkeys([*run_manifest.get("models_used", []), model]))
    run_manifest["status"] = "visual_review_pending"
    _publish(run_dir, run_manifest)
    print(f"creative outputs ready: {len(generated)}")
    print(f"visual review required: {len(generated)}")
    print(f"run: {run_manifest['run_id']}")
    for item in generated:
        print(f"outputs/{item['name']}")


def _generate(stage: str, brief: dict[str, Any], images: dict[str, dict[str, Any]], known: dict[str, Any],
              run_manifest: dict[str, Any], provider: dict[str, str] | None, references: Path, outputs: Path,
              caller: Callable[..., tuple[bytes, str]], model: str) -> list[dict[str, Any]]:
    generated: list[dict[str, Any]] = []
    try:
        if stage == "edit":
            generated = _generate_low_stage(brief, images, provider or {}, references, outputs, caller, model)
        elif stage == "masters":
            generated = _generate_master_stage(brief, images, provider or {}, references, outputs, caller, model)
        else:
            generated = _generate_adaptation_stage(brief, run_manifest, known, outputs, provider, model, caller)
    except BaseException:
        _discard(generated, outputs, outputs.parent, run_manifest)
        raise
    return generated


def _discard(generated: list[dict[str, Any]], outputs: Path, run_dir: Path, run_manifest: dict[str, Any]) -> None:
    for item in generated:
        (outputs / item["name"]).unlink(missing_ok=True)
    run_manifest["status"] = "failed"
    run_manifest["updated_at"] = _now()
    (run_dir / "manifest.json").write_text(json.dumps(run_manifest, indent=2) + "\n")
