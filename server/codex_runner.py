"""Codex as Bob's brain: its command line. Its output is turned into Bob's events by
server.brain_events.CodexEvents.

Every turn gets the whole policy (sandbox, writable folders, shell environment, Bob's tools, model), resumed or
not: a resumed Codex session does not keep the sandbox it started with (0.180 fell back to read-only), so nothing
may rely on it. Only what `exec resume` cannot take (--cd, --add-dir) goes on a new conversation alone; the
session keeps its working directory, and the folders go in as config on every turn.

Codex filters the environment its shell gets, so only Bob's non-secret keys are passed to it, never the
container's environment, which holds admin credentials and deployment secrets.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from server.agent_runner import bob_mcp_config

APP_ROOT = Path(__file__).resolve().parents[1]


def codex_command(runner, session_id: str | None, prompt: str, workspace, policy) -> tuple[list[str], dict[str, str]]:
    # Codex's shell always runs in its bubblewrap sandbox; there is no bypass. The container's seccomp profile
    # (docker/seccomp-bwrap.json) allows bwrap.
    if not runner._hosted_sandbox_available():
        raise RuntimeError('Codex sandbox is unavailable: bubblewrap (bwrap) is not installed in the container')
    environment = os.environ.copy()
    environment.update(policy.environment or {})
    if policy.model:
        environment['BOB_AGENT_MODEL'] = policy.model
    writable = _writable_roots(environment)
    args = [runner.executable, 'exec', *(['resume'] if session_id else [])]
    args += ['-c', 'sandbox_mode="workspace-write"',
             '-c', f'sandbox_workspace_write.writable_roots={json.dumps(writable)}']
    for key in runner.SHELL_ENV_KEYS:
        if environment.get(key):
            args += ['-c', f'shell_environment_policy.set.{key}={json.dumps(str(environment[key]))}']
    for key, value in bob_mcp_config(environment):
        args += ['-c', f'{key}={json.dumps(value)}']
    if not session_id:
        args += ['--cd', str(workspace), *[option for root in writable for option in ('--add-dir', root)]]
    args += ['--json', '--skip-git-repo-check', *(['--model', policy.model] if policy.model else [])]
    return [*args, *([session_id] if session_id else []), prompt], environment


def _writable_roots(environment: dict[str, str]) -> list[str]:
    """The app root (conversation workspaces link to its skills and CLI, so Codex must allow it) and Bob's state."""
    roots = [str(APP_ROOT)]
    for key in ('BOB_STATE_ROOT', 'BOB_SHARED_STATE_ROOT'):
        if environment.get(key):
            resolved = str(Path(environment[key]).expanduser().resolve())
            if resolved not in roots:
                roots.append(resolved)
    return roots
