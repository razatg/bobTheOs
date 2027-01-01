"""Typed STDIO MCP boundary for Bob analysis and hosted JTBD scheduling."""

from __future__ import annotations

import datetime as dt
import functools
import re
import uuid

import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from kernel.runtime import analysis as plugin_analysis
from kernel.runtime.analysis import AnalysisToolError
from kernel.dates import resolve_period_dates
from kernel.errors import CommandError
from kernel.memory import search, store as memory
from lib.bob.mcp.tools import BOB_TOOLS
from server.schedule_tools import with_schedule_tools


class BobToolServer(MCPServer):
    """Every tool answers. A tool that stops (Bob's CLI helpers call die(), or anything raises SystemExit)
    returns an error instead of exiting, which would shut the server down and leave every other call
    unanswered. Bob's own error messages reach the agent so it can correct the call."""

    def tool(self, *args, **kwargs):
        register = super().tool(*args, **kwargs)

        def decorate(function):
            @functools.wraps(function)
            def answer(*call_args, **call_kwargs):
                try:
                    return function(*call_args, **call_kwargs)
                except (AnalysisToolError, CommandError, ValueError) as exc:
                    # Bob's own messages are safe to show; the SDK hides any other exception's text.
                    raise ToolError(getattr(exc, "message", None) or str(exc)) from None
                except SystemExit as exc:   # a plugin's own die() carries its message the same way
                    raise ToolError(getattr(exc, "message", None) or f"the tool stopped (exit {exc.code})") from None
            register(answer)
            return function

        return decorate


server = BobToolServer(
    "bob",
    instructions=(
        "Before any plugin command in a turn, send your plan with bob_eval. "
        "bob_resolve_dates and the scheduling tools are Bob's own. The data catalogue, prepare, analyze, "
        "exploration, publish and decision tools work on the data of a plugin in this conversation that has "
        "analysis tools (always name it with plugin), for the resource in scope (name it with resource "
        "when the plugin has several here). "
        "Save to the client wiki only with bob_memory_save, and only after the user agrees. "
        "Use the scheduling tools only for Bob JTBD jobs in the authenticated Chat. Never create an "
        "external Codex, ChatGPT, Page, Space, or operating-system automation."
    ),
)


def _workspace() -> Path:
    exploration = os.environ.get("BOB_EXPLORATION_DIR", "")
    return Path(exploration).parent if exploration else Path.cwd()


def _step(step: str, request: dict, plugin: str, resource: str) -> dict[str, object]:
    return plugin_analysis.run_step(step, request, plugin=plugin, resource=resource, workspace=_workspace())


@server.tool(name="bob_resolve_dates", structured_output=True)
def bob_resolve_dates(period: str = "", from_date: str = "", to_date: str = "") -> dict[str, object]:
    """Resolve a Bob date alias or validate one explicit inclusive date window."""
    if from_date or to_date:
        if not from_date or not to_date:
            raise AnalysisToolError("both from_date and to_date are required for a custom period")
        try:
            start, end = dt.date.fromisoformat(from_date), dt.date.fromisoformat(to_date)
        except ValueError as exc:
            raise AnalysisToolError("dates must use YYYY-MM-DD") from exc
        if start > end:
            raise AnalysisToolError("from_date must not be after to_date")
        windows = [(start, end)]
    elif period.strip():
        windows = resolve_period_dates(period)
    else:
        raise AnalysisToolError("provide a period alias or an explicit date window")
    return {"windows": [{"from": start.isoformat(), "to": end.isoformat()} for start, end in windows]}


@server.tool(name="bob_data_catalog", structured_output=True)
def bob_data_catalog(plugin: str, resource: str = "") -> dict[str, object]:
    """List a plugin's registered datasets, dimensions, metrics, operations, and limits."""
    return _step("catalog", {}, plugin, resource)


@server.tool(name="bob_prepare_data", structured_output=True)
def bob_prepare_data(
    dataset: str,
    from_date: str,
    to_date: str,
    reason: str,
    question: str,
    plugin: str,
    resource: str = "",
) -> dict[str, object]:
    """Prepare one registered dataset of a plugin for the resource in scope, fetching only when absent."""
    return _step("prepare", {"dataset": dataset, "from_date": from_date, "to_date": to_date, "reason": reason,
                             "question": question}, plugin, resource)


@server.tool(name="bob_analyze", structured_output=True)
def bob_analyze(
    analysis_name: str,
    sources: dict[str, str],
    operations: list[dict[str, object]],
    final_table: str,
    plugin: str,
    resource: str = "",
) -> dict[str, object]:
    """Run a validated operation graph over prepared datasets of the resource in scope."""
    return _step("analyze", {"analysis_name": analysis_name, "sources": sources, "operations": operations,
                             "final_table": final_table}, plugin, resource)


@server.tool(name="bob_materialize_exploration", structured_output=True)
def bob_materialize_exploration(sources: dict[str, str], plugin: str, resource: str = "") -> dict[str, object]:
    """Materialize prepared tables for a Codex-sandboxed Pandas exploration."""
    return plugin_analysis.materialize(sources, plugin=plugin, resource=resource)


@server.tool(name="bob_verify_exploration", structured_output=True)
def bob_verify_exploration(analysis_name: str, sources: dict[str, str], code_file: str,
                           result_file: str, method_summary: str, plugin: str,
                           resource: str = "") -> dict[str, object]:
    """Verify the saved result of a confirmed Codex-sandboxed Pandas exploration."""
    return plugin_analysis.verify({"analysis_name": analysis_name, "sources": sources, "code_file": code_file,
                                   "result_file": result_file, "method_summary": method_summary},
                                  plugin=plugin, resource=resource)


@server.tool(name="bob_publish_result", structured_output=True)
def bob_publish_result(
    result_handle: str,
    title: str,
    output_format: str,
    user_confirmed: bool,
    plugin: str,
    resource: str = "",
) -> dict[str, object]:
    """Save a confirmed result to the wiki as a page (markdown), or a page with a CSV file (csv)."""
    if not user_confirmed:
        raise AnalysisToolError("explicit user confirmation is required before publishing")
    return _step("publish", {"result_handle": result_handle, "title": title, "output_format": output_format},
                 plugin, resource)


@server.tool(name="bob_record_decision", structured_output=True)
def bob_record_decision(decision: dict[str, object], result_handles: list[str], plugin: str,
                        resource: str = "") -> dict[str, object]:
    """Record a recommendation and what you expect of it, with copies of the results it rests on (result_handles, may be
    empty when `evidence` names files), so it can be reviewed later. decision: situation, recommendation, prediction
    {metric, direction, baseline, days, entity}, and proposal: the saved proposal it is about, if any."""
    return plugin_analysis.record_decision(dict(decision), list(result_handles), plugin=plugin, resource=resource)


@server.tool(name="bob_search", structured_output=True)
def bob_search(query: str = "", page: str = "", kind: str = "", since: str = "", limit: int = 10,
               offset: int = 0) -> dict[str, object]:
    """Find what Bob already knows, or read it: the client's wiki (pages and proposals from every plugin, goals,
    metrics, account notes) and recorded decisions. query: words to look for. page: a page it found, to read; a
    long one comes in parts: next_offset says where the next starts (pass it as offset) when you need more. kind: about | analysis | proposal | review | creative | report | metric | client | brand | decision.
    since: YYYY-MM-DD. A proposal comes with whether it is live and what bob_make_live needs for it."""
    if page:
        return search.read_page(page, offset=offset)
    return {"found": search.find(query, kind=kind, since=since, limit=limit)}


@server.tool(name="bob_memory_save", structured_output=True)
def bob_memory_save(kind: str, title: str, body: str, period: str = "", resource: str = "",
                    files: list[str] | None = None) -> dict[str, object]:
    """Save a page to the client wiki (Bob's memory). Call only after the user agreed to save.

    kind: analysis | proposal | review | creative | report (work) or about | metric | client | brand
    (knowledge). Bob's kernel decides where it goes from what this turn ran, and writes where its
    numbers came from; give no path. body is Markdown. period: the data period, e.g. 2025-08-01..2025-11-30.
    resource: only for kind about, the resource it describes. files: workspace files to attach
    (e.g. a CSV or the images of a creative). Saving the same title again replaces the page and keeps
    the old one in its history."""
    return memory.save_from_turn(kind, title, body, period=period, resource=resource, files=files or [],
                                 tool_plugins=BOB_TOOLS)


PLAN: dict[str, str] = {}   # this turn's plan: each turn starts its own tool server
PLAN_FIRST = ("Plan first: call bob_eval with what was asked, the data, the approach and what you will deliver, then "
              "run this again. Nothing was run.")
CHECKS = ("Does the data name only what the answer needs?",
          "Is any of it already here (the files below, or data this conversation pulled)?",
          "Does the approach name the plugin's method, or say why yours is better?")
CARRY_ON = ("Carry on now and finish this turn's work; change the plan only if a check below says so. Nobody "
            "approves a plan: only making changes live needs the person's approval.")
SKIPPED = {"plugins", "wiki", "node_modules", "__pycache__"}
BOBS_OWN = {"AGENTS.md", "CLAUDE.md", "SOUL.md", "bob"}   # Bob writes these each turn (kernel.runtime.workspace)


def _here(limit: int = 30) -> list[str]:
    """This conversation's own files (scripts, queries, outputs), newest first, with when each was written."""
    root, found = _workspace(), []
    for path in [*root.glob("*"), *root.glob("*/*")]:
        parts = path.relative_to(root).parts
        if path.is_file() and not path.is_symlink() and "/".join(parts) not in BOBS_OWN \
                and not any(p.startswith(".") or p in SKIPPED for p in parts):
            found.append((path.stat().st_mtime, "/".join(parts)))
    return [f"{name} ({dt.datetime.fromtimestamp(when):%Y-%m-%d %H:%M})" for when, name in sorted(found)[::-1][:limit]]


@server.tool(name="bob_eval", structured_output=True)
def bob_eval(asked: str, data: str, approach: str, deliver: str) -> dict[str, object]:
    """Your plan for this turn, before any plugin command: asked (the question in one line), data (what answers
    it and how narrow: entities, period, filters), approach (the plugin's method you follow, or a better one and
    why), deliver (what the person gets). The plan is for you: nobody approves it. Bob replies with what is
    already in this conversation and three questions to check it against; then carry on and finish the work in
    this turn. Only making changes live needs the person's approval; saving a proposal does not. Call it again
    only when the approach or the question changes."""
    plan = {"asked": asked, "data": data, "approach": approach, "deliver": deliver}
    if plan == PLAN:
        return {"planned": "already, for this turn", "plan": PLAN}
    revised = bool(PLAN)
    PLAN.clear()
    PLAN.update(plan)
    return {"planned": "revised" if revised else "yes", "next": CARRY_ON, "already_here": _here(), "check": list(CHECKS)}


@server.tool(name="bob_plugin_run", structured_output=True)
def bob_plugin_run(plugin: str, command: str) -> dict[str, object]:
    """Run an uploaded plugin: always use this, not ./bob run in the shell, so it gets the keys its Admin
    entered (you never see them), its libraries and its network. command: what follows `./bob run <plugin>`,
    i.e. a command from its listing (`help` lists them, `help <command>` gives its options), or its code as its
    docs write it (e.g. `python -m growthos compare --top 10`), plus `--resource NAME` / `--for NAME` when needed. Files in this conversation named as options are
    handed to it. Returns its output and exit code, and under `saved` each table it
    saved, with its rows and columns in order; a result it saves goes to the wiki."""
    import argparse
    import io
    import shlex

    from kernel.runtime import cli

    words = shlex.split(command or "")
    if not plugin or not words:
        raise ToolError("give the plugin's name and the command to run")
    waiting = not PLAN and words[0] != "help"
    if waiting and os.environ.get("BOB_PLAN_REQUIRED") == "1":
        raise ToolError(PLAN_FIRST)
    out, err, saved = io.StringIO(), io.StringIO(), []    # its own: the agent may run several at once
    code = cli.run_package_command(argparse.Namespace(package_name=plugin, package_command=words[0], list=False,
                                                      args=words[1:]), saved=saved, out=out, err=err)
    return {"exit_code": code, "output": out.getvalue()[-20000:], "error": err.getvalue()[-8000:],
            **({"saved": "\n".join(saved)} if saved else {}),
            **({"note": "No plan this turn: send one with bob_eval."} if waiting else {})}


@server.tool(name="bob_make_live", structured_output=True)
def bob_make_live(plugin: str, command: str, plan: str, approval_hash: str, resource: str = "") -> dict[str, object]:
    """Make an approved proposal live on its platform (any plugin that changes things). Call it only after the
    user's own message approved the exact changes you showed them. command: the plugin's apply command, e.g.
    bid-budget-apply. plan and approval_hash: as Bob gave them when the
    proposal was saved (bob_search gives them again). resource: the account, when the plugin has several here.
    Bob checks the approval and the user's permission, runs the plugin with the user's own sign-in, and records
    each change's receipt in the plan and on its decision. Returns how many changes ended in each status, and the
    receipts (only those not live, when there are many). Report them as they are: live, held or failed."""
    import os

    from kernel.runtime.make_live import MakeLiveError, Request, make_live

    try:
        return make_live(Request(plugin, command, plan, approval_hash, resource), dict(os.environ))
    except MakeLiveError as exc:
        raise ToolError(f"nothing was sent: {exc}") from None


@server.tool(name="bob_plugin_fetch", structured_output=True)
def bob_plugin_fetch(link: str, name: str = "") -> dict[str, object]:
    """Download a plugin from a public GitHub link into this conversation (Plugin Builder), at one exact commit.
    link: a repository, a tag or branch of it, or a folder in it (https://github.com/OWNER/REPO/tree/TAG/FOLDER).
    name: the folder to put it in, under plugins/ (default: the plugin's folder or repository name). Returns
    the folder to read and submit, the commit, and the source to pass to bob_plugin_submit. Bob downloads it,
    not your shell: use this, never curl or git, to fetch a plugin."""
    import os
    import re
    from pathlib import Path

    from kernel.catalog import github

    exploration = os.environ.get("BOB_EXPLORATION_DIR", "")
    workspace = Path(exploration).parent if exploration else Path.cwd()
    match = github.LINK.match((link or "").strip())
    if not match:
        raise ToolError("give a GitHub link: https://github.com/OWNER/REPO, or .../tree/TAG/FOLDER for a folder")
    chosen = (name or (match[3] or match[2]).rstrip("/").split("/")[-1]).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", chosen):
        raise ToolError("name: letters, digits, dots, dashes or underscores only")
    target = workspace / "plugins" / chosen
    try:
        found = github.fetch(link, target)
    except github.FetchError as exc:
        raise ToolError(str(exc)) from None
    return {**found, "path": f"plugins/{chosen}"}


@server.tool(name="bob_plugin_submit", structured_output=True)
def bob_plugin_submit(folder: str, source: str = "", review: str = "") -> dict[str, object]:
    """Submit a plugin folder in the workspace (Plugin Builder). Bob checks it, installs its libraries, runs
    its test (or each command once on its sample data), and makes it a personal plugin: only this user can
    use it, with no internet or keys, until their Admin approves it for the client. On problems, nothing is
    submitted: tell the person what the plugin's author must fix; never change the plugin yourself. folder: a
    path relative to the workspace, with package.yaml at its top. source: where it came from when fetched, as
    bob_plugin_fetch returns it: https://github.com/owner/repo@<commit>, with :<folder> for a folder
    of the repository. review: your summary for the Admin, in
    Markdown, as the plugin-builder skill describes (what it does, sites, keys, what it writes, anything unusual,
    and for an update what changed)."""
    from kernel.catalog.submit import submit_folder

    return submit_folder(folder, source=source, review=review)


@server.tool(name="bob_schedule_list", structured_output=True)
def bob_schedule_list() -> dict[str, object]:
    """List the current user's scheduled jobs in this Chat so references can be resolved safely."""
    return with_schedule_tools(lambda tools: tools.list())


@server.tool(name="bob_schedule_create", structured_output=True)
def bob_schedule_create(prompt: str, days: str, local_time: str, repeat: str = "weekly") -> dict[str, object]:
    """Schedule a prompt (Scheduler plugin). `days`: weekdays such as "Monday and Friday", "weekdays" or "daily";
    `local_time`: such as "9 am" or "18:30"; `repeat`: "weekly" (every week) or "once" (the next of those days)."""
    return with_schedule_tools(lambda tools: tools.create(prompt, days, local_time, repeat))


@server.tool(name="bob_schedule_update", structured_output=True)
def bob_schedule_update(days: str, local_time: str, task_id: str = "") -> dict[str, object]:
    """Move one scheduled job to new days ("Monday and Friday", "weekdays", "daily") and a local time."""
    return with_schedule_tools(lambda tools: tools.update(days, local_time, task_id))


@server.tool(name="bob_schedule_pause", structured_output=True)
def bob_schedule_pause(task_id: str = "") -> dict[str, object]:
    """Pause one scheduled job without deleting its history."""
    return with_schedule_tools(lambda tools: tools.pause(task_id))


@server.tool(name="bob_schedule_resume", structured_output=True)
def bob_schedule_resume(task_id: str = "") -> dict[str, object]:
    """Resume one paused job and calculate its next future occurrence."""
    return with_schedule_tools(lambda tools: tools.resume(task_id))


@server.tool(name="bob_schedule_run_now", structured_output=True)
def bob_schedule_run_now(task_id: str = "") -> dict[str, object]:
    """Queue one manual occurrence without moving the recurring deadline."""
    return with_schedule_tools(lambda tools: tools.run_now(task_id))


@server.tool(name="bob_schedule_delete", structured_output=True)
def bob_schedule_delete(task_id: str = "", confirm: bool = False) -> dict[str, object]:
    """Request deletion, or confirm a deletion the user explicitly approved within ten minutes."""
    return with_schedule_tools(lambda tools: tools.delete(task_id, confirm))


def main() -> None:
    # One tool server per conversation: it works in the conversation's folder, set once. Changing folder per call
    # is shared by the whole process, so two calls at once (the agent runs plugins in parallel) undid each other's.
    if os.environ.get("BOB_EXPLORATION_DIR"):
        os.chdir(_workspace())
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
