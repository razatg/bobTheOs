"""Can every sandbox Bob uses actually run a command in this container?

Bob has no unsandboxed mode: Codex's shell runs in Codex's own bubblewrap sandbox, Claude's shell in
Claude Code's, and plugin runs in Bob's (kernel.runtime.run). Each sets bubblewrap up differently (Codex
always mounts a fresh /proc), so a check of a plain bwrap call can pass while a brain's shell is dead.
This runs the real sandboxes:

- `codex`: Codex's own sandbox (`codex sandbox -- true`), exactly as its shell starts.
- `plugins`: the bubblewrap call Bob's plugin runs make.
- `bubblewrap`: bwrap itself; Claude Code has no command to test its sandbox, and its nested mode needs no more.

The container's entrypoint runs `python -m server.sandbox_check` and refuses to start if any fails;
`/api/health` reports the same results.
"""
from __future__ import annotations

import functools
import shutil
import subprocess
import sys

TIMEOUT = 20


def _run(argv: list[str]) -> str | None:
    """None when the command ran and exited 0, else what went wrong."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT, cwd="/tmp")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if done.returncode == 0:
        return None
    return " ".join((done.stderr or done.stdout or f"exit {done.returncode}").split())[:500]


def _plugin_argv() -> list[str]:
    from kernel.runtime.run import _proc_mount

    return ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", *_proc_mount(), "--tmpfs", "/tmp",
            "--unshare-all", "--die-with-parent", "true"]


def checks() -> dict[str, dict[str, object]]:
    """Each sandbox's result: {"ok": True} or {"ok": False, "error": "..."}; skipped where it can't apply."""
    if not sys.platform.startswith("linux"):
        return {"skipped": {"ok": True, "note": "sandboxes only run on Linux (the container)"}}
    if not shutil.which("bwrap"):
        return {"bubblewrap": {"ok": False, "error": "bwrap is not installed"}}
    commands = {"bubblewrap": ["bwrap", "--ro-bind", "/", "/", "--unshare-all", "--die-with-parent", "true"],
                "plugins": _plugin_argv()}
    if shutil.which("codex"):
        commands["codex"] = ["codex", "sandbox", "--", "true"]
    results = {}
    for name, argv in commands.items():
        error = _run(argv)
        results[name] = {"ok": True} if error is None else {"ok": False, "error": error}
    return results


@functools.cache
def startup_checks() -> dict[str, dict[str, object]]:
    """The results once per process, for /api/health (the container doesn't change while it runs)."""
    return checks()


def broken(results: dict[str, dict[str, object]]) -> dict[str, str]:
    return {name: str(r.get("error", "")) for name, r in results.items() if not r.get("ok")}


def main() -> int:
    failed = broken(checks())
    for name, error in failed.items():
        print(f"Bob's {name} sandbox cannot run a command in this container: {error}", file=sys.stderr)
    if failed:
        print("Start Bob with docker-compose.yml as is: its security_opt block (seccomp profile, apparmor and "
              "systempaths) is what bubblewrap needs. Check: docker inspect <container> --format "
              "'{{json .HostConfig.SecurityOpt}}'", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
