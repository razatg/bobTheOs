"""Run one declared package command against one resource's inputs and data folder.

The script sees: the package code (read-only), the resource's inputs and its writable data folder,
and a minimal environment. It never receives Bob's environment, credentials or other resources' data.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from kernel.catalog.manifest import PLACEHOLDER_PATTERN, PackageManifest

RUN_TIMEOUT_SECONDS = 300
OUTPUT_LIMIT = 200_000


class RunError(ValueError):
    """The command cannot be run as asked."""


@dataclass(frozen=True)
class ResourcePaths:
    root: Path

    @property
    def inputs(self) -> Path:
        return self.root / "inputs"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def wiki(self) -> Path:
        return self.root / "wiki"

    @property
    def run_log(self) -> Path:
        return self.root / "logs" / "runs.jsonl"

    def input_file(self, name: str) -> Path:
        folder = self.inputs / name
        files = sorted(p for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
        if len(files) != 1:
            raise RunError(f"input '{name}' has not been uploaded for this resource")
        return files[0]


@dataclass(frozen=True)
class RunResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    sandbox: str


def build_argv(manifest: PackageManifest, command: str, resource: ResourcePaths, python: str,
               extra_args: list[str]) -> list[str]:
    template = manifest.commands.get(command)
    if template is None:
        known = ", ".join(sorted(manifest.commands)) or "none"
        raise RunError(f"'{command}' is not a command of package {manifest.name} (commands: {known})")

    def fill(match) -> str:
        key = match.group(1)
        if key == "data":
            return str(resource.data)
        return str(resource.input_file(key.split(".", 1)[1]))

    parts = shlex.split(template)
    filled = [PLACEHOLDER_PATTERN.sub(fill, part) for part in parts]
    return [python, *filled[1:], *extra_args]


def run_command(manifest: PackageManifest, package_dir: Path, resource: ResourcePaths, command: str,
                extra_args: list[str] | None = None, *, python: str, sandbox: str = "process",
                timeout: int = RUN_TIMEOUT_SECONDS) -> RunResult:
    resource.data.mkdir(parents=True, exist_ok=True)
    argv = build_argv(manifest, command, resource, python, list(extra_args or []))
    if sandbox == "bwrap":
        argv = _bwrap(argv, package_dir, resource, Path(python))
    started = time.monotonic()
    try:
        completed = subprocess.run(argv, cwd=package_dir, env=_minimal_env(resource, python), capture_output=True,
                                   text=True, timeout=timeout, check=False)
        code, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
    except subprocess.TimeoutExpired as exc:
        code, stdout, stderr = 124, _text(exc.stdout), f"stopped after {timeout} seconds"
    result = RunResult(command=command, exit_code=code, stdout=stdout[-OUTPUT_LIMIT:],
                       stderr=stderr[-OUTPUT_LIMIT:], seconds=round(time.monotonic() - started, 2), sandbox=sandbox)
    _log(resource, manifest, result, extra_args or [])
    return result


def default_sandbox() -> str:
    """bwrap where the container allows it; Docker Desktop's VM does not permit nested namespaces."""
    configured = os.getenv("BOB_PACKAGE_SANDBOX", "").strip().lower()
    if configured in {"bwrap", "process"}:
        return configured
    hosted = os.getenv("BOB_RUNTIME", "hosted").strip().lower() == "hosted"
    return "bwrap" if hosted and shutil.which("bwrap") else "process"


def _minimal_env(resource: ResourcePaths, python: str) -> dict[str, str]:
    return {
        "PATH": f"{Path(python).parent}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(resource.data),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "BOB_DATA_DIR": str(resource.data),
    }


def _bwrap(argv: list[str], package_dir: Path, resource: ResourcePaths, python: Path) -> list[str]:
    """Whole filesystem read-only, Bob's state hidden, only this resource writable, no network."""
    state_mounts = [str(p) for p in (Path("/data"), Path(os.getenv("BOB_STATE_ROOT", "/data/client"))) if p.exists()]
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--unshare-all", "--die-with-parent"]
    for mount in state_mounts:
        args += ["--tmpfs", mount]
    for path in {package_dir.resolve(), python.resolve().parent.parent}:
        args += ["--ro-bind", str(path), str(path)]
    args += ["--ro-bind", str(resource.inputs.resolve()), str(resource.inputs.resolve()),
             "--bind", str(resource.data.resolve()), str(resource.data.resolve()),
             "--chdir", str(package_dir.resolve())]
    return [*args, *argv]


def _log(resource: ResourcePaths, manifest: PackageManifest, result: RunResult, extra_args: list[str]) -> None:
    resource.run_log.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "package": manifest.name,
        "version": manifest.version,
        "command": result.command,
        "args": extra_args,
        "exit_code": result.exit_code,
        "seconds": result.seconds,
        "sandbox": result.sandbox,
    }
    with resource.run_log.open("a") as handle:
        handle.write(json.dumps(record) + "\n")


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")
