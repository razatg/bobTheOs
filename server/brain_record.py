"""Record a brain's real output for the translator tests (tests/brain_output/). Run it where Bob runs, after
upgrading a brain, and save what it prints as tests/brain_output/<brain>-<version>.jsonl:

    python -m server.brain_record codex  > codex-0.180.0.jsonl
    python -m server.brain_record claude > claude-2.1.232.jsonl

One short turn that runs one shell command and answers DONE: a session, a step, an answer and usage, which is
everything Bob reads. It costs a few thousand tokens. Paths are replaced with /work and /home so the recording
holds nothing of this machine.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PROMPT = "Run the shell command `echo bob-check` once. Then reply with exactly: DONE"


def command(brain: str, folder: str) -> tuple[list[str], dict[str, str]]:
    if brain == "codex":
        from server.brains import codex_default_model

        return (["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write", "--cd", folder,
                 "--model", codex_default_model(), PROMPT], dict(os.environ))
    from server.claude_runner import PASSTHROUGH, QUIET, claude_executable, claude_settings

    from server.brains import brain_credentials, claude_default_model
    from server.models import SecretStore, Store

    store = Store(os.environ["BOB_METADATA_DB"])
    environment = {key: os.environ[key] for key in PASSTHROUGH if os.environ.get(key)} | QUIET
    environment |= brain_credentials(store, SecretStore(), "claude")
    return ([claude_executable(), "-p", PROMPT, "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
             "--permission-mode", "bypassPermissions", "--settings", json.dumps(claude_settings(None)),
             "--model", claude_default_model(store)], environment)


def record(brain: str) -> str:
    with tempfile.TemporaryDirectory() as folder:
        args, environment = command(brain, folder)
        out = subprocess.run(args, cwd=folder, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=300).stdout
        for path, name in ((str(Path(folder).resolve()), "/work"), (folder, "/work"), (str(Path.home()), "/home")):
            out = out.replace(path, name)
    return re.sub(r"sk-ant-[A-Za-z0-9_-]+", "sk-ant-REDACTED", out)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("codex", "claude"):
        print(__doc__, file=sys.stderr)
        return 2
    sys.stdout.write(record(argv[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
