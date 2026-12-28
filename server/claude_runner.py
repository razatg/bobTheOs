"""Claude Code as Bob's brain: its command line. Its output is turned into Bob's events by
server.brain_events.ClaudeEvents.

Unlike Codex, Claude Code gives its Bash tool the whole process environment, so the process is
started with a minimal one: Bob's non-secret keys, its own settings and the sign-in token. Never
ANTHROPIC_API_KEY (it would override the Team plan token and bill the API instead).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from server.agent_runner import BOB_TOOLS, bob_mcp_server

APP_ROOT = Path(__file__).resolve().parents[1]
QUIET = {"DISABLE_UPDATES": "1", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
         "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
         # Same limit as Codex (tool_timeout_sec): a plugin run (bob_plugin_run) may take up to 30 minutes.
         "MCP_TOOL_TIMEOUT": "1900000"}
# NODE_EXTRA_CA_CERTS: a company network that re-signs encrypted traffic (e.g. a proxy like Netskope) gives its
# certificate this way, so Claude still reaches Anthropic. Unset everywhere else.
PASSTHROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "CLAUDE_CONFIG_DIR", "NODE_EXTRA_CA_CERTS")


def claude_executable() -> str:
    return os.getenv("BOB_CLAUDE_BIN", "").strip() or shutil.which("claude") or "claude"


def claude_command(runner, session_id: str | None, prompt: str, workspace, policy) -> tuple[list[str], dict[str, str]]:
    keys = (*runner.SHELL_ENV_KEYS, "BOB_METADATA_DB", "BOB_SCHEDULE_CONVERSATION_ID", "BOB_HOST_JOB_ID")
    environment = {key: os.environ[key] for key in PASSTHROUGH if os.environ.get(key)}
    environment.update(QUIET)
    environment.update({key: str(value) for key, value in (policy.environment or {}).items() if key in keys and value})
    if policy.model:
        environment["BOB_AGENT_MODEL"] = policy.model
    environment.update(policy.credentials or {})
    command, child_args, _cwd, tools = bob_mcp_server({**(policy.environment or {}), **environment})
    hidden = [f"mcp__bob__{name}" for name in ALL_BOB_TOOLS if name not in tools]
    args = [claude_executable(), "-p", prompt, "--output-format", "stream-json", "--verbose",
            "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {"bob": {"command": command, "args": child_args}}}),
            "--permission-mode", "bypassPermissions", "--settings", json.dumps(claude_settings(policy))]
    if hidden:
        args += ["--disallowedTools", *hidden]
    for root in _allowed_roots(policy):
        args += ["--add-dir", root]
    if policy.model:
        args += ["--model", policy.model]
    if session_id:
        args += ["--resume", session_id]
    return args, environment


def claude_settings(policy) -> dict[str, object]:
    """Never read Bob's secret store, and always run Bash inside Claude Code's bubblewrap sandbox (no bypass)."""
    secret_root = str(Path(os.getenv("BOB_SECRET_ROOT", "data/secrets")).expanduser().resolve())
    return {"permissions": {"deny": [f"Read(/{secret_root}/**)", f"Edit(/{secret_root}/**)"]},
            "sandbox": {"enabled": True, "enableWeakerNestedSandbox": True, "allowUnsandboxedCommands": False,
                        "failIfUnavailable": True, "filesystem": {"denyRead": [secret_root]},
                        # No internet from the shell: Bob's tools fetch what a turn needs (bob_plugin_fetch).
                        "network": {"allowedDomains": []}}}


def _allowed_roots(policy) -> list[str]:
    roots = [str(APP_ROOT)]
    for key in ("BOB_STATE_ROOT", "BOB_SHARED_STATE_ROOT"):
        value = (policy.environment or {}).get(key)
        if value and str(Path(value).resolve()) not in roots:
            roots.append(str(Path(value).resolve()))
    return roots


# Every tool Bob's MCP server offers; a turn hides the ones its scope or mode does not allow.
ALL_BOB_TOOLS = tuple(BOB_TOOLS)
