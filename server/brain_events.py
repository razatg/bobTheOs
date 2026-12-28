"""What Bob reads from a brain, in Bob's own events, and the one translator per brain that produces them.

Bob runs a brain (Codex, Claude Code) as a program and reads its output line by line. Each brain writes its own
format and may change it in any release. Only this file knows those formats: every line a brain writes passes
through its translator, and the rest of Bob (the runner, the activity feed, usage, provenance, the Sessions
view) reads only these events. Their names are the ones Bob has always recorded, so saved history reads the same.

  {"type": "thread.started", "thread_id": str}               the brain's session, to resume the next turn
  {"type": "turn.started"}                                   the brain began the turn
  {"type": "item.started" | "item.updated" | "item.completed", "item": {"type": STEP, ...}}
                                                             a step: STEP is agent_message (words to the user),
                                                             reasoning, command_execution (command, exit_code,
                                                             aggregated_output, status), mcp_tool_call (server,
                                                             tool, arguments, status), file_change, web_search,
                                                             todo_list, or tool_call (any other tool, by name)
  {"type": "turn.completed", "usage": {"input_tokens", "cached_input_tokens", "output_tokens"}}
  {"type": "result", "result": str}                          the final answer, when the brain gives one apart
  {"type": "error", "message": str}                          a reason the brain gave, in words

Only the answer is required. A turn without a session id or usage still answers; a turn whose output gives no
answer and no reason fails with a message that says the brain's format may have changed. An `error` alone does not
fail a turn (Codex reports a retried connection as one): a translator sets `failed` when the brain says the turn
failed, and `reasons` holds what it said.

Every translator is tested against real output recorded from the brain version Bob pins (tests/brain_output/,
written by `python -m server.brain_record`). Upgrading a brain means recording its output again: a change in
format fails a test there, not a chat. docs/brain-translators.md explains the approach.
"""

from __future__ import annotations

import json
import re

STEP_EVENTS = ("item.started", "item.updated", "item.completed")
EXIT_CODE = re.compile(r"(?:exit code|exited with code)\s*:?\s*(\d+)", re.I)


class CodexEvents:
    """`codex exec --json`: its events are close to Bob's, so most pass through; errors are unwrapped to words."""

    def __init__(self):
        self.reasons: list[str] = []
        self.failed = False

    def __call__(self, event: dict) -> list[dict]:
        kind = event.get("type")
        if kind == "thread.started":
            return [{"type": kind, "thread_id": event.get("thread_id")}]
        if kind == "turn.started":
            return [{"type": kind}]
        if kind in STEP_EVENTS:
            return [{"type": kind, "item": event["item"]}] if isinstance(event.get("item"), dict) else []
        if kind == "turn.completed":
            usage = _usage(event.get("usage"), "input_tokens", "cached_input_tokens", "output_tokens")
            return [{"type": kind, **({"usage": usage} if usage else {})}]
        if kind in ("error", "turn.failed"):
            reason = _words(event.get("message") or event.get("error"))
            self.reasons.append(reason)
            self.failed = self.failed or kind == "turn.failed"
            return [{"type": "error", "message": reason}]
        return []


class ClaudeEvents:
    """`claude -p --output-format stream-json`: messages with content blocks, and a tool's result arriving in a
    later message than its call, so calls wait in `pending` until their result comes."""

    def __init__(self):
        self.pending: dict[str, dict[str, object]] = {}
        self.reasons: list[str] = []
        self.failed = False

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
        out = []
        raw = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        if raw:
            cached = _int(raw.get("cache_read_input_tokens"))
            total_in = _int(raw.get("input_tokens")) + cached + _int(raw.get("cache_creation_input_tokens"))
            out.append({"type": "turn.completed", "usage": {"input_tokens": total_in, "cached_input_tokens": cached,
                                                            "output_tokens": _int(raw.get("output_tokens"))}})
        if event.get("is_error") or event.get("subtype") != "success":
            reason = str(event.get("result") or "; ".join(event.get("errors") or []) or event.get("subtype"))[:2000]
            self.reasons.append(reason)
            self.failed = True
            return [*out, {"type": "error", "message": reason}]
        return [*out, {"type": "result", "result": str(event.get("result") or "")}]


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


def _words(text) -> str:
    """The readable part of an error: brains wrap the model's reply as JSON inside the message."""
    from server.agent_runner import redact_event_text

    for _ in range(6):   # at most a few layers: event, reply, error
        if isinstance(text, dict):
            text = text.get("message") or text.get("error") or json.dumps(text)
            continue
        try:
            text = json.loads(text)
        except (TypeError, ValueError):
            break
    return redact_event_text(text, 2048).strip()


def _usage(raw, *keys: str) -> dict[str, int]:
    return {key: _int(raw.get(key)) for key in keys} if isinstance(raw, dict) else {}


def _int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0
