"""Files one plugin hands to another, in formats Bob's kernel defines. Neither plugin names the other.

A plugin declares what it `produces` and `accepts` in package.yaml; Bob (the brain) chains them in a
conversation, and `./bob run` copies a handed-over file, and every file it lists, into the receiving
plugin's run (kernel.runtime.cli).

image-set (version 1): images to work from.
    {"type": "image-set", "version": 1, "title": "...", "notes": "guidance for whoever uses the set",
     "source": {"plugin": "<producer>", "resource": "<Bob resource id>", "ref": "<opaque, for the producer>"},
     "images": [{"id": "<producer's id>", "file": "images/a.png", "width": 1200, "height": 628,
                 "label": "LOW", "notes": "..."}]}

creative (version 1): what a creative run made.
    {"type": "creative", "version": 1, "run_id": "...", "title": "...",
     "source": <the image set's source, unchanged, when the run worked from one>,
     "outputs": [{"file": "outputs/a.png", "media": "image" | "video", "width": 1200, "height": 628,
                  "derived_from": ["<image id>", ...], "role": "edit" | "master" | "adaptation" | "video",
                  "status": "ready" | "pending" | "rejected" | "superseded"}]}

Paths inside a file are relative to the file and never leave its folder. `source.ref` belongs to the
producer: only the producer reads it (an ad platform keeps its own placement record there, for example).
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

IMAGE_SET, CREATIVE = "image-set", "creative"
HANDOFF_TYPES = (IMAGE_SET, CREATIVE)
VERSION = 1
_LISTS = {IMAGE_SET: "images", CREATIVE: "outputs"}
OUTPUT_STATUSES = ("ready", "pending", "rejected", "superseded")


class HandoffError(ValueError):
    """A handed-over file Bob cannot use."""


def read(path: Path) -> dict:
    """A handoff document, checked; raises HandoffError."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise HandoffError(f"{path.name} is not readable JSON: {exc}") from exc
    problems = check(doc)
    if problems:
        raise HandoffError(f"{path.name}: " + "; ".join(problems))
    return doc


def kind_of(path: Path) -> str:
    """The handoff type of a JSON file, or '' when it is not one."""
    if path.suffix.lower() != ".json":
        return ""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return ""
    return str(doc.get("type", "")) if isinstance(doc, dict) and doc.get("type") in HANDOFF_TYPES else ""


def check(doc: object) -> list[str]:
    if not isinstance(doc, dict) or doc.get("type") not in HANDOFF_TYPES:
        return [f"type must be one of: {', '.join(HANDOFF_TYPES)}"]
    if doc.get("version") != VERSION:
        return [f"version must be {VERSION}"]
    items = doc.get(_LISTS[doc["type"]])
    if not isinstance(items, list):
        return [f"{_LISTS[doc['type']]} must be a list"]
    problems = [problem for item in items for problem in _check_item(doc["type"], item)]
    source = doc.get("source")
    if source is not None and not (isinstance(source, dict) and str(source.get("plugin", "")).strip()):
        problems.append("source must name the plugin that made it")
    return problems


def files(doc: dict) -> list[str]:
    """The relative files a document lists."""
    return [str(item["file"]) for item in doc.get(_LISTS[doc["type"]], []) if isinstance(item, dict)]


def source(doc: dict) -> dict:
    value = doc.get("source")
    return value if isinstance(value, dict) else {}


def _check_item(kind: str, item: object) -> list[str]:
    if not isinstance(item, dict):
        return ["every entry must be an object"]
    problems = []
    file = str(item.get("file", ""))
    if not safe_relative(file):
        problems.append(f"file '{file}' must be a relative path inside the document's folder")
    if kind == IMAGE_SET and not str(item.get("id", "")).strip():
        problems.append(f"image {file} needs an id")
    if kind == CREATIVE and item.get("status", "pending") not in OUTPUT_STATUSES:
        problems.append(f"output {file} has an unknown status")
    if kind == CREATIVE and not isinstance(item.get("derived_from", []), list):
        problems.append(f"output {file}: derived_from must be a list of image ids")
    return problems


def safe_relative(value: str) -> bool:
    path = PurePosixPath(value)
    return bool(value) and not path.is_absolute() and ".." not in path.parts and "\\" not in value
