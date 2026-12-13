"""Would Bob accept this plugin? The same checks Bob runs when a plugin is imported, for a plugin's own repository.

    python -m contract.check <plugin folder>            # a plugin in its own repository, or a folder of one
    python -m contract.check <plugin folder> --built-in # a plugin that ships inside Bob (packages/<name>)
    python -m contract.check <plugin folder> --no-tests # everything but running its test

It runs, in order: the layout, package.yaml against the contract it names (contract/ver_1.2.md), Bob's own
import checks (kernel.catalog.check), its libraries, that it imports nothing of Bob's, that each documented
argument is one its command takes, and finally its own test the way Bob runs it: in a fresh folder, with no keys,
and with no network when bubblewrap (bwrap) is on the machine. Exit code 1 when anything would stop the import.
"""

from __future__ import annotations

import argparse
import ast
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kernel.catalog.check import Finding, check_package  # noqa: E402
from kernel.catalog.deps import allowed_libraries, base_name, ensure_environment, DependencyError  # noqa: E402
from kernel.catalog.manifest import (CONTRACT, CONTRACT_PATTERN, PLACEHOLDER_PATTERN, PYPROJECT,  # noqa: E402
                                     ManifestError, PackageManifest, load_manifest_text, python_requirements)
from kernel.runtime.run import ResourcePaths, run_command  # noqa: E402

BOB_MODULES = {"kernel", "lib", "server"}
SKIPPED_FOLDERS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".github"}
PINNED = re.compile(r"^[A-Za-z0-9_.\-\[\],]+\s*==\s*[A-Za-z0-9_.+!\-]+\s*(;.*)?$")


@dataclass
class Report:
    folder: Path
    findings: list[Finding]

    @property
    def ok(self) -> bool:
        return not any(f.level == "error" for f in self.findings)

    def text(self) -> str:
        lines = [f"Bob plugin check: {self.folder}"]
        for level in ("error", "warning", "ok"):
            for finding in (f for f in self.findings if f.level == level):
                mark = {"error": "✗", "warning": "!", "ok": "✓"}[level]
                lines.append(f"  {mark} {finding.message}")
        lines.append("Bob would accept it." if self.ok else "Bob would refuse it: fix the ✗ lines.")
        return "\n".join(lines)


def check(folder: Path, *, built_in: bool = False, run_tests: bool = True) -> Report:
    folder = folder.resolve()
    findings: list[Finding] = []
    manifest_file = folder / "package.yaml"
    if not manifest_file.is_file():
        return Report(folder, [Finding("error", "no package.yaml here: a plugin is a repository, or a folder of one, "
                                                "with package.yaml at its top (contract/ver_1.2.md)")])
    text = manifest_file.read_text()
    try:
        manifest = load_manifest_text(text)
    except ManifestError as exc:
        return Report(folder, [Finding("error", f"package.yaml: {problem}") for problem in exc.problems])
    findings.append(Finding("ok", f"package.yaml: {manifest.name} version {manifest.version}, contract {manifest.contract}"))
    findings += _layout(folder, manifest, text)
    findings += check_package(folder, manifest, uploaded=not built_in, cli_commands=_cli_commands() if built_in else None)
    requirements, library_findings = _libraries(folder, manifest)
    findings += library_findings
    findings += _bob_imports(folder, manifest)
    if run_tests and requirements is not None and not any(f.level == "error" for f in findings):
        findings += _run(folder, manifest, requirements)
    return Report(folder, findings)


def _newer(manifest: PackageManifest) -> bool:
    found = CONTRACT_PATTERN.match(manifest.contract)
    return bool(found) and int(found[2]) >= 1


def _layout(folder: Path, manifest: PackageManifest, text: str) -> list[Finding]:
    """What every plugin repository has. Required from ver_1.1; a ver_1.0 plugin is warned."""
    level = "error" if _newer(manifest) else "warning"
    findings = []
    if not re.search(r"(?m)^contract:", text):
        findings.append(Finding(level, f"package.yaml should say which contract it was written for: contract: {CONTRACT}"))
    for name, why in (("README.md", "what it does and how to use it"),
                      ("CHANGELOG.md", "what changed in each version, for the Admin who approves it")):
        if not (folder / name).is_file():
            findings.append(Finding(level, f"{name} is missing: {why}"))
    changelog = folder / "CHANGELOG.md"
    if changelog.is_file() and not re.search(rf"(?mi)^#+\s*(version\s*)?v?{manifest.version}\b", changelog.read_text()):
        findings.append(Finding(level, f"CHANGELOG.md has no entry for version {manifest.version} "
                                       f"(a heading such as '## {manifest.version}')"))
    if manifest.commands and not manifest.test:
        findings.append(Finding(level, "package.yaml has no test: the command that checks it, e.g. "
                                       "python -m unittest discover -s tests (it must pass with no keys and no network)"))
    return findings


def _libraries(folder: Path, manifest: PackageManifest) -> tuple[tuple[str, ...] | None, list[Finding]]:
    try:
        requirements = python_requirements(manifest, folder)
    except ManifestError as exc:
        return None, [Finding("error", problem) for problem in exc.problems]
    findings = []
    if manifest.python_project:
        if not (folder / "uv.lock").is_file():
            findings.append(Finding("warning", "uv.lock is missing: lock the versions you tested with (uv lock)"))
        loose = [r for r in requirements if not PINNED.match(r)]
        if loose:
            findings.append(Finding("error", f"{PYPROJECT}: pin each library to the version you tested "
                                             f"(name==version): {', '.join(loose)}"))
    elif requirements and _newer(manifest):
        findings.append(Finding("warning", f"python lists names only; use python: {PYPROJECT} to pin versions"))
    ships = {base_name(r) for r in _bob_dependencies()}
    needs_approval = sorted({base_name(r) for r in requirements} - ships - allowed_libraries())
    if needs_approval:
        findings.append(Finding("warning", f"the Admin must approve {', '.join(needs_approval)} once "
                                           "(not on Bob's list of libraries plugins may use)"))
    return requirements, findings


def _bob_dependencies() -> list[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text()).get("project") or {}
    return list(project.get("dependencies") or [])


def _python_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*.py") if not SKIPPED_FOLDERS & set(p.relative_to(folder).parts))


def _bob_imports(folder: Path, manifest: PackageManifest) -> list[Finding]:
    """A plugin meets Bob only through the contract: no import of Bob's code (kernel, lib, server) or of another
    plugin's. Its tests may import its own code however its repository is laid out."""
    own = f"packages.{manifest.name.replace('-', '_')}"
    found = []
    for path in _python_files(folder):
        relative = path.relative_to(folder).as_posix()
        if relative.startswith("tests/"):
            continue
        try:
            tree = ast.parse(path.read_text(errors="replace"))
        except SyntaxError as exc:
            found.append(Finding("error", f"{relative} is not valid Python: {exc.msg} (line {exc.lineno})"))
            continue
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else []
            for name in names:
                top = name.split(".")[0]
                if top in BOB_MODULES or top == "packages" and name != own and not name.startswith(own + "."):
                    found.append(Finding("error", f"{relative} imports {name}, which is Bob's (or another "
                                                  "plugin's): copy what it needs into the plugin"))
    return found


def _run(folder: Path, manifest: PackageManifest, requirements: tuple[str, ...]) -> list[Finding]:
    """Install its libraries into a throwaway environment, check each documented argument, run its test."""
    findings = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            environment = ensure_environment(Path(tmp) / "home", requirements,
                                             locked=folder if manifest.python_project else None)
        except (DependencyError, subprocess.CalledProcessError) as exc:
            return [Finding("error", f"its libraries could not be installed: {exc}")]
        sandbox = "bwrap" if _bwrap_works() else "process"
        resource = ResourcePaths(Path(tmp) / "resource")
        findings += _arguments(folder, manifest, resource, environment.python)
        if not manifest.test:
            return findings
        words = shlex.split(manifest.test)
        result = run_command(manifest, folder, resource, words[0], words[1:], python=environment.python,
                             sandbox=sandbox)
        where = "with no keys and no network" if sandbox == "bwrap" else \
            "with no keys (network not blocked: bubblewrap is not on this machine)"
        if result.exit_code == 0:
            findings.append(Finding("ok", f"its test passed {where} ({result.seconds}s)"))
        else:
            tail = (result.stderr or result.stdout).strip()[-1500:]
            findings.append(Finding("error", f"its test failed {where} (exit {result.exit_code}):\n{tail}"))
    return findings


def _bwrap_works() -> bool:
    """bubblewrap is installed and may make a sandbox here (some machines forbid the namespaces it needs)."""
    if not sys.platform.startswith("linux") or not shutil.which("bwrap"):
        return False
    probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--unshare-all", "true"], capture_output=True)
    return probe.returncode == 0


def _arguments(folder: Path, manifest: PackageManifest, resource: ResourcePaths, python: str) -> list[Finding]:
    """Each argument package.yaml documents (`args`) is passed as --<name>: its --help must mention it."""
    findings = []
    for name, info in manifest.command_info.items():
        args = info.get("args") or {}
        if not args:
            continue
        # The command as written up to its first option or placeholder (`python run.py compare`), then --help.
        words = []
        for word in shlex.split(manifest.commands[name])[1:]:
            if word.startswith("-") or PLACEHOLDER_PATTERN.search(word):
                break
            words.append(word)
        try:
            result = subprocess.run([python, *words, "--help"], cwd=folder, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            result = None
        if result is None or result.returncode != 0:
            findings.append(Finding("warning", f"command '{name}' --help did not work, so its documented "
                                               "arguments were not checked"))
            continue
        missing = [arg for arg in args if f"--{arg}" not in result.stdout + result.stderr]
        if missing:
            findings.append(Finding("error", f"command '{name}' documents {', '.join('--' + a for a in missing)}, "
                                             "which its --help does not list"))
    return findings


def _cli_commands() -> set[str]:
    from server.packages_api import cli_commands

    return cli_commands()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m contract.check", description=__doc__.split("\n\n")[0])
    parser.add_argument("folder", type=Path, help="the plugin: a repository or a folder of one, with package.yaml")
    parser.add_argument("--built-in", action="store_true", help="a plugin that ships inside Bob (packages/<name>)")
    parser.add_argument("--no-tests", action="store_true", help="skip installing its libraries and running its test")
    args = parser.parse_args(argv)
    report = check(args.folder, built_in=args.built_in, run_tests=not args.no_tests)
    print(report.text())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
