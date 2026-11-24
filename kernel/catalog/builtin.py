"""Plugins that ship with Bob's code (`packages/<name>/package.yaml`): reviewed, always live. An engineered one
runs Bob's own commands; the others, such as Creative Studio, run through `./bob run` like uploads."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kernel.catalog.manifest import PackageManifest, load_manifest_text
from kernel.catalog.registry import _read_questions


@dataclass(frozen=True)
class BuiltinPackage:
    folder: Path
    manifest_yaml: str
    questions: list[str]

    def manifest(self) -> PackageManifest:
        return load_manifest_text(self.manifest_yaml)


def builtin_packages(packages_root: Path) -> list[BuiltinPackage]:
    found = []
    for manifest in sorted(packages_root.glob("*/package.yaml")):
        found.append(BuiltinPackage(folder=manifest.parent, manifest_yaml=manifest.read_text(),
                                    questions=_read_questions(manifest.parent)))
    return found
