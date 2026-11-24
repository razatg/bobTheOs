"""Unpack an uploaded package zip into the contract layout, ignoring what a package does not need."""

from __future__ import annotations

import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_ENTRIES = 100_000          # everything in the zip, including folders we ignore
MAX_FILES = 2_000              # files we keep or offer as inputs
MAX_TOTAL_BYTES = 300 * 1024 * 1024
IGNORED_SEGMENTS = {"__MACOSX", ".venv", "venv", "__pycache__", ".git", "node_modules", ".pytest_cache"}
KEPT_TOP_FILES = {"package.yaml", "AGENTS.md", "README.md"}
KEPT_DIRS = {"skills", "tools", "tests", "knowledge"}
DATA_SUFFIXES = {".csv", ".tsv", ".json", ".xlsx", ".xls", ".parquet", ".txt"}
OUTPUT_DATA_DIRS = {"processed", "output", "outputs", "cache", "tmp"}


MACOS_METADATA = "macOS metadata files (__MACOSX, ._*, .DS_Store)"


def _is_macos_metadata(path: PurePosixPath) -> bool:
    return "__MACOSX" in path.parts or path.name == ".DS_Store" or path.name.startswith("._")


class UploadError(ValueError):
    """The archive cannot be accepted."""


@dataclass(frozen=True)
class CleanResult:
    kept: tuple[str, ...]
    ignored: tuple[str, ...]
    offered_inputs: tuple[str, ...]


def clean_archive(archive: Path, package_dir: Path, inputs_dir: Path) -> CleanResult:
    """Extract only contract files into `package_dir` and candidate data files into `inputs_dir`."""
    try:
        with zipfile.ZipFile(archive) as bundle:
            entries = _safe_entries(bundle)
            prefix = _common_root(entries)
            kept: list[str] = []
            ignored: list[str] = []
            offered: list[str] = []
            selected: list[tuple[zipfile.ZipInfo, str, PurePosixPath]] = []
            for info in entries:
                original = PurePosixPath(info.filename)
                if _is_macos_metadata(original):
                    if MACOS_METADATA not in ignored:
                        ignored.append(MACOS_METADATA)
                    continue
                relative = PurePosixPath(*original.parts[len(prefix):])
                if not relative.parts:
                    continue
                kind, target = classify(relative)
                if kind == "ignore":
                    ignored.append(str(relative))
                else:
                    selected.append((info, kind, target))
            _check_limits([info for info, _, _ in selected])
            for info, kind, target in selected:
                root = package_dir if kind == "keep" else inputs_dir
                destination = root.joinpath(*target.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with bundle.open(info) as source, destination.open("wb") as sink:
                    shutil.copyfileobj(source, sink)
                (kept if kind == "keep" else offered).append(str(target))
    except zipfile.BadZipFile as exc:
        raise UploadError("the upload is not a zip file") from exc
    return CleanResult(tuple(sorted(kept)), tuple(sorted(_collapse(ignored))), tuple(sorted(offered)))


def classify(path: PurePosixPath) -> tuple[str, PurePosixPath]:
    """Return ("keep" | "input" | "ignore", destination path) for one archive file."""
    parts = path.parts
    name = parts[-1]
    if _always_ignored(parts):
        return "ignore", path
    if len(parts) == 1:
        return ("keep", path) if name in KEPT_TOP_FILES else ("ignore", path)
    if parts[0] == ".agents" and len(parts) > 2 and parts[1] == "skills":
        return "keep", PurePosixPath("skills", *parts[2:])
    if parts[0] in KEPT_DIRS:
        return "keep", path
    if parts[0] == "data" and len(parts) > 2 and parts[1].lower() not in OUTPUT_DATA_DIRS:
        if PurePosixPath(name).suffix.lower() in DATA_SUFFIXES:
            return "input", PurePosixPath(*parts[1:])
    return "ignore", path


def _always_ignored(parts: tuple[str, ...]) -> bool:
    name = parts[-1]
    return any(part in IGNORED_SEGMENTS for part in parts) or name == ".DS_Store" or name.startswith(("._", ".tmp"))


def _safe_entries(bundle: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    entries = [info for info in bundle.infolist() if not info.is_dir()]
    if len(entries) > MAX_ENTRIES:
        raise UploadError(f"the zip has more than {MAX_ENTRIES} entries")
    for info in entries:
        path = PurePosixPath(info.filename)
        if path.is_absolute() or ".." in path.parts or "\\" in info.filename:
            raise UploadError(f"unsafe path in zip: {info.filename}")
    return entries


def _check_limits(selected: list[zipfile.ZipInfo]) -> None:
    for info in selected:
        if stat.S_ISLNK(info.external_attr >> 16):
            raise UploadError(f"links are not allowed in a plugin: {info.filename}")
    if len(selected) > MAX_FILES:
        raise UploadError(f"the plugin has more than {MAX_FILES} files after cleaning")
    if sum(info.file_size for info in selected) > MAX_TOTAL_BYTES:
        raise UploadError("the plugin is larger than 300 MB unpacked after cleaning")


def _common_root(entries: list[zipfile.ZipInfo]) -> tuple[str, ...]:
    """Strip one wrapping folder (e.g. `irf/`) when every real file sits inside it."""
    roots = {
        PurePosixPath(info.filename).parts[0]
        for info in entries
        if PurePosixPath(info.filename).parts and PurePosixPath(info.filename).parts[0] != "__MACOSX"
    }
    if len(roots) != 1:
        return ()
    root = next(iter(roots))
    if root in KEPT_DIRS or root in {".agents", "data", "wiki"}:
        return ()
    nested = all(
        len(PurePosixPath(info.filename).parts) > 1
        for info in entries
        if PurePosixPath(info.filename).parts[0] == root
    )
    return (root,) if nested else ()


def _collapse(paths: list[str]) -> list[str]:
    """Report ignored folders once (e.g. `.venv/`) instead of every file inside them."""
    collapsed: set[str] = set()
    for path in paths:
        if path == MACOS_METADATA:
            collapsed.add(path)
            continue
        parts = PurePosixPath(path).parts
        marker = next((i for i, part in enumerate(parts) if part in IGNORED_SEGMENTS), None)
        if marker is not None:
            collapsed.add("/".join(parts[: marker + 1]) + "/")
        elif parts[0] == "wiki" and len(parts) > 1:
            collapsed.add("wiki/")
        elif parts[0] == "data" and len(parts) > 2:
            collapsed.add(f"data/{parts[1]}/")
        else:
            collapsed.add(path)
    return list(collapsed)
