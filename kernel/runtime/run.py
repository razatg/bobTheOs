"""Run one declared package command against one resource's inputs and data folder.

The script sees: the package code (read-only), the resource's inputs and its writable data folder,
and a minimal environment. It never receives Bob's environment, credentials or other resources' data.
"""

from __future__ import annotations

import functools
import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from kernel.runtime import data_log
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
    def run_log(self) -> Path:
        return self.root / "logs" / "runs.jsonl"

    def input_file(self, name: str) -> Path:
        folder = self.inputs / name
        files = sorted(p for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
        if len(files) != 1:
            raise RunError(f"input '{name}' has not been uploaded for this resource")
        return files[0]


@dataclass(frozen=True)
class RunExtras:
    """What a conversation adds to a run: copied-in files, the plugin's secrets, where it leaves a result."""
    staged: Path | None = None        # read-only: files handed to this run
    secrets_file: Path | None = None  # read-only: this plugin's secrets for this client
    result_dir: Path | None = None    # writable: result.json for Bob's memory
    network: bool = False             # the manifest declares hosts it calls
    variables: tuple[tuple[str, str], ...] = ()   # the plugin's keys and settings under the names its code reads
    secret_dir: Path | None = None    # read-only: key files those variables point at
    sign_in_file: Path | None = None  # read-only: the user's own sign-in for this plugin (manifest sign_in)
    proposal_file: Path | None = None  # read-only, inside `staged`: the approved proposal to make live

    def environment(self) -> dict[str, str]:
        env = dict(self.variables)
        if self.staged:
            env["BOB_INPUT_DIR"] = str(self.staged)
        if self.secrets_file:
            env["BOB_SECRETS_FILE"] = str(self.secrets_file)
        if self.sign_in_file:
            env["BOB_SIGN_IN_FILE"] = str(self.sign_in_file)
        if self.proposal_file:
            env["BOB_PROPOSAL_FILE"] = str(self.proposal_file)
        if self.result_dir:
            env["BOB_RESULT_DIR"] = str(self.result_dir)
        return env


@dataclass(frozen=True)
class RunResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    sandbox: str
    wrote: tuple[Path, ...] = ()   # files it saved or changed in its data folder


def build_argv(manifest: PackageManifest, command: str, resource: ResourcePaths, python: str,
               extra_args: list[str]) -> list[str]:
    template = manifest.commands.get(command)
    if template is None:
        return _as_written(manifest, command, python, extra_args)

    def fill(match) -> str:
        key = match.group(1)
        if key == "data":
            return str(resource.data)
        return str(resource.input_file(key.split(".", 1)[1]))

    parts = shlex.split(template)
    filled = [PLACEHOLDER_PATTERN.sub(fill, part) for part in parts]
    return [python, *filled[1:], *extra_args]


def _as_written(manifest: PackageManifest, program: str, python: str, extra_args: list[str]) -> list[str]:
    """A command as the plugin's own docs write it: `python ...` (the plugin's Python, wherever the docs say
    python, python3 or .venv/bin/python) or one of the programs it declares (`binaries`)."""
    if Path(program).name in PYTHON_NAMES:
        return [python, *extra_args]
    if program in manifest.binaries and shutil.which(program):
        return [shutil.which(program), *extra_args]
    known = ", ".join(sorted(manifest.commands)) or "none"
    raise RunError(f"'{program}' is not a command of plugin {manifest.name} (commands: {known}); run its scripts "
                   f"as `python ...`" + (f" or with {', '.join(manifest.binaries)}" if manifest.binaries else ""))


def run_command(manifest: PackageManifest, package_dir: Path, resource: ResourcePaths, command: str,
                extra_args: list[str] | None = None, *, python: str, sandbox: str = "process",
                timeout: int | None = None, extras: RunExtras | None = None) -> RunResult:
    extras = extras or RunExtras()
    timeout = timeout or manifest.timeout or RUN_TIMEOUT_SECONDS
    # Both folders are mounted into the sandbox, and bwrap refuses to mount one that doesn't exist: a plugin
    # that takes no uploads (Meta Ads, Creative Studio) never gets an inputs folder otherwise.
    resource.data.mkdir(parents=True, exist_ok=True)
    resource.inputs.mkdir(parents=True, exist_ok=True)
    argv = build_argv(manifest, command, resource, python, list(extra_args or []))
    if sandbox == "bwrap":
        argv = _bwrap(argv, package_dir, resource, Path(python), extras)
    started = time.monotonic()
    run_id = extras.result_dir.name if extras.result_dir else ""
    # Bob records what the run writes, so old data can be cleared later (kernel.runtime.data_log, server.cleanup).
    with data_log.watching(resource.data, manifest.name, command, run_id, os.environ.get("BOB_METADATA_DB", ""),
                           os.environ.get("BOB_CLIENT_INSTANCE_ID", "")) as wrote:
        try:
            completed = subprocess.run(argv, cwd=package_dir, env={**_minimal_env(resource, python), **extras.environment()},
                                       preexec_fn=lambda: _limit(timeout), capture_output=True,
                                       text=True, timeout=timeout, check=False)
            code, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
            why = ending(code, stderr)
            stderr = f"{stderr.rstrip()}\n{why}\n".lstrip() if why else stderr
        except subprocess.TimeoutExpired as exc:
            code, stdout, stderr = 124, _text(exc.stdout), stopped_message(timeout)
    result = RunResult(command=command, exit_code=code, stdout=stdout[-OUTPUT_LIMIT:],
                       stderr=stderr[-OUTPUT_LIMIT:], seconds=round(time.monotonic() - started, 2), sandbox=sandbox,
                       wrote=tuple(resource.data / path for path in wrote))
    _log(resource, manifest, result, extra_args or [])
    return result


def stopped_message(timeout: int) -> str:
    """What a run stopped at its time limit tells the agent: what it kept is kept, so the same command continues."""
    return (f"stopped after {timeout} seconds, the plugin's time limit. What it saved in its data folder before "
            "stopping is kept: run the same command again to continue where it stopped.")


def ending(code: int, stderr: str) -> str:
    """Why a run ended, when its own output cannot say: it was killed (a signal, directly or through bwrap's
    128 + signal) or it ran out of memory. Empty when the run ended on its own."""
    number = -code if code < 0 else code - 128 if 128 < code < 160 else 0
    if number in KILLED:
        return f"Bob: the run was {KILLED[number]}."
    if "MemoryError" in stderr[-2000:]:
        return (f"Bob: the run ran out of memory ({MEMORY_LIMIT // 1024 ** 3} GB per run). Ask for less data at a "
                "time, or work through it in parts.")
    return ""


PYTHON_NAMES = {"python", "python3"}
MEMORY_LIMIT = 8 * 1024 ** 3        # address space; video tools need room
FILE_LIMIT = 2 * 1024 ** 3          # largest file a run may write
OPEN_FILES = 1024
KILLED = {9: "killed (most often the machine ran out of memory): ask for less data at a time, or work through it "
             "in parts",
          24: "stopped at its CPU time limit",
          25: f"stopped: it tried to write a file over {FILE_LIMIT // 1024 ** 3} GB",
          11: "stopped by a crash in its code (segmentation fault)"}


def _limit(timeout: int) -> None:
    """In the child, before the command starts: CPU time, memory, file size and open files. Runaway or
    copied code (a miner, a loop that fills the disk) stops at these. Limits the platform lacks are skipped."""
    import resource

    for name, value in (("RLIMIT_CPU", timeout), ("RLIMIT_AS", MEMORY_LIMIT), ("RLIMIT_FSIZE", FILE_LIMIT),
                        ("RLIMIT_NOFILE", OPEN_FILES)):
        limit = getattr(resource, name, None)
        if limit is None:
            continue
        try:
            current = resource.getrlimit(limit)[1]
            resource.setrlimit(limit, (min(value, current) if current != resource.RLIM_INFINITY else value,) * 2)
        except (ValueError, OSError):
            continue


def default_sandbox() -> str:
    """bwrap wherever it is installed. The server image always has it, and refuses to start if it can't run;
    "process" is only for development machines without bwrap (e.g. tests on a Mac)."""
    configured = os.getenv("BOB_PACKAGE_SANDBOX", "").strip().lower()
    if configured in {"bwrap", "process"}:
        return configured
    return "bwrap" if shutil.which("bwrap") else "process"


def _minimal_env(resource: ResourcePaths, python: str) -> dict[str, str]:
    env = {
        "PATH": f"{Path(python).parent}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(resource.data),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "BOB_DATA_DIR": str(resource.data),
        "BOB_OUTPUT_DIR": str(resource.data),
    }
    if os.environ.get("BOB_TODAY"):   # the date Bob treats as today (checks and evaluations pin it)
        env["BOB_TODAY"] = os.environ["BOB_TODAY"]
    return env


@functools.cache
def _proc_mount() -> list[str]:
    """A fresh /proc for the sandbox where the kernel allows it. Inside Docker it refuses that mount, so /proc is
    left empty instead: never the container's own, which would show the plugin other runs' processes."""
    try:
        probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--proc", "/proc", "--unshare-all", "true"],
                               capture_output=True, timeout=10)
        return ["--proc", "/proc"] if probe.returncode == 0 else ["--tmpfs", "/proc"]
    except (OSError, subprocess.TimeoutExpired):
        return ["--tmpfs", "/proc"]


def _bwrap(argv: list[str], package_dir: Path, resource: ResourcePaths, python: Path,
           extras: RunExtras | None = None) -> list[str]:
    """Whole filesystem read-only, Bob's state hidden, only this resource writable; network only when the
    plugin declares the hosts it calls (bwrap cannot limit it to those hosts; the declaration is reviewed
    at upload)."""
    extras = extras or RunExtras()
    state_mounts = [str(p) for p in (Path("/data"), Path(os.getenv("BOB_STATE_ROOT", "/data/client"))) if p.exists()]
    args = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", *_proc_mount(), "--tmpfs", "/tmp",
            "--unshare-all", "--die-with-parent", *(["--share-net"] if extras.network else [])]
    for mount in state_mounts:
        args += ["--tmpfs", mount]
    # The plugin's own environment (python is <env>/bin/python, which may sit under Bob's hidden state) and the
    # interpreter it links to.
    for path in sorted({package_dir.resolve(), python.parent.parent.resolve(), python.resolve().parent.parent}):
        args += ["--ro-bind", str(path), str(path)]
    args += ["--ro-bind", str(resource.inputs.resolve()), str(resource.inputs.resolve()),
             "--bind", str(resource.data.resolve()), str(resource.data.resolve())]
    for path in (extras.staged, extras.secrets_file, extras.secret_dir, extras.sign_in_file):
        if path:
            args += ["--ro-bind", str(path.resolve()), str(path.resolve())]
    if extras.result_dir:
        args += ["--bind", str(extras.result_dir.resolve()), str(extras.result_dir.resolve())]
    args += ["--chdir", str(package_dir.resolve())]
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
