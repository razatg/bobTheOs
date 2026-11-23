"""Claude Code as Bob's brain: the command line and an event translator.

`claude -p --output-format stream-json` events are turned into the Codex-shaped events the rest of
Bob already records and reads (activity feed, ledger typing, schedule-tool detection, usage).

Unlike Codex, Claude Code gives its Bash tool the whole process environment, so the process is
started with a minimal one: Bob's non-secret keys, its own settings and the sign-in token. Never
ANTHROPIC_API_KEY (it would override the Team plan token and bill the API instead).
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from server.agent_runner import bob_mcp_server

APP_ROOT = Path(__file__).resolve().parents[1]
QUIET = {"DISABLE_UPDATES": "1", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
         "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
         # Same limit as Codex (tool_timeout_sec 70): a stuck Bob tool must not stall a turn for minutes.
         "MCP_TOOL_TIMEOUT": "70000"}
PASSTHROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "CLAUDE_CONFIG_DIR", "BOB_RUNTIME")
EXIT_CODE = re.compile(r"(?:exit code|exited with code)\s*:?\s*(\d+)", re.I)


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
    command, child_args, _cwd, tools = bob_mcp_server({**(policy.environment or {}), **environment},
                                                       getattr(policy, "schedule_action", None))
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
    """Never read Bob's secret store; on hosted Linux, also run Bash inside Claude Code's bubblewrap sandbox."""
    secret_root = str(Path(os.getenv("BOB_SECRET_ROOT", "data/secrets")).expanduser().resolve())
    settings: dict[str, object] = {"permissions": {"deny": [f"Read(/{secret_root}/**)", f"Edit(/{secret_root}/**)"]}}
    if os.getenv("BOB_RUNTIME", "hosted").strip().lower() == "hosted":
        # Docker Desktop's VM forbids nested namespaces (as for Codex); there Docker is the boundary.
        settings["sandbox"] = {"enabled": True, "enableWeakerNestedSandbox": True, "allowUnsandboxedCommands": False,
                               "failIfUnavailable": True, "filesystem": {"denyRead": [secret_root]}}
    return settings


def _allowed_roots(policy) -> list[str]:
    roots = [str(APP_ROOT)]
    for key in ("BOB_STATE_ROOT", "BOB_SHARED_STATE_ROOT"):
        value = (policy.environment or {}).get(key)
        if value and str(Path(value).resolve()) not in roots:
            roots.append(str(Path(value).resolve()))
    return roots


# Every tool Bob's MCP server offers; a turn hides the ones its mode does not allow.
ALL_BOB_TOOLS = (
    "bob_resolve_dates", "bob_data_catalog", "bob_prepare_data", "bob_analyze", "bob_materialize_exploration",
    "bob_verify_exploration", "bob_publish_result", "bob_record_decision", "bob_schedule_list", "bob_schedule_create",
    "bob_schedule_update", "bob_schedule_pause", "bob_schedule_resume", "bob_schedule_run_now", "bob_schedule_delete",
)


class ClaudeEvents:
    """Translate one Claude Code stream-json event into zero or more Codex-shaped events."""

    def __init__(self):
        self.pending: dict[str, dict[str, object]] = {}
        self.error = ""

    def __call__(self, event: dict) -> list[dict]:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return [{"type": "thread.started", "thread_id": event.get("session_id")}]
        if kind == "assistant" and not event.get("parent_tool_use_id"):
            return self._assistant(event)
        if kind == "user":
            return self._results(event)
        if kind == "result":
            return self._result(event)
        return []

    def _assistant(self, event: dict) -> list[dict]:
        out = []
        for block in (event.get("message") or {}).get("content") or []:
            if block.get("type") == "text" and block.get("text"):
                out.append({"type": "item.completed", "item": {"type": "agent_message", "text": block["text"]}})
            elif block.get("type") == "tool_use":
                item = _tool_item(block)
                self.pending[block.get("id", "")] = item
                out.append({"type": "item.started", "item": {**item, "status": "in_progress"}})
        return out

    def _results(self, event: dict) -> list[dict]:
        out = []
        content = (event.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            item = self.pending.pop(block.get("tool_use_id", ""), None)
            if not item:
                continue
            text = _text(block.get("content"))
            failed = bool(block.get("is_error"))
            if item["type"] == "command_execution":
                code = _exit_code(event.get("tool_use_result"), text, failed)
                item = {**item, "exit_code": code, "aggregated_output": text[-4000:]}
                failed = code != 0
            out.append({"type": "item.completed", "item": {**item, "status": "failed" if failed else "completed"}})
        return out

    def _result(self, event: dict) -> list[dict]:
        usage = event.get("usage") or {}
        if event.get("is_error") or event.get("subtype") != "success":
            self.error = str(event.get("result") or "; ".join(event.get("errors") or []) or event.get("subtype"))[:2000]
        cached = int(usage.get("cache_read_input_tokens") or 0)
        total_in = int(usage.get("input_tokens") or 0) + cached + int(usage.get("cache_creation_input_tokens") or 0)
        return [{"type": "turn.completed", "usage": {"input_tokens": total_in, "cached_input_tokens": cached,
                                                     "output_tokens": int(usage.get("output_tokens") or 0)}},
                {"type": "result", "result": "" if self.error else str(event.get("result") or "")}]


def _tool_item(block: dict) -> dict[str, object]:
    name, arguments = str(block.get("name") or ""), block.get("input") or {}
    if name == "Bash":
        return {"type": "command_execution", "command": str(arguments.get("command") or "")}
    if name.startswith("mcp__"):
        _, server, tool = (name.split("__", 2) + ["", ""])[:3]
        return {"type": "mcp_tool_call", "server": server, "tool": tool, "arguments": arguments}
    return {"type": "tool_call", "name": name}


def _exit_code(structured, text: str, failed: bool) -> int:
    if isinstance(structured, dict):
        for key in ("exit_code", "exitCode", "returnCode", "code"):
            if isinstance(structured.get(key), int):
                return structured[key]
        if structured.get("interrupted"):
            return 130
    match = EXIT_CODE.search(text or "")
    if match:
        return int(match.group(1))
    return 1 if failed else 0


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""
