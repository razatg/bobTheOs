"""Typed STDIO MCP boundary for Bob analysis and hosted JTBD scheduling."""

from __future__ import annotations

import contextlib
import datetime as dt
import functools
import re
import uuid

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from packages.google_ads.tools.performance.adhoc import (
    MAX_PREVIEW_ROWS,
    AnalysisError,
    AnalysisResult,
    PreparedDataset,
    catalog,
    run_analysis,
)
from packages.google_ads.tools.performance.adhoc_data import prepare_dataset, publish_result
from packages.google_ads.tools.performance.exploration import materialize_sources, verify_exploration
from kernel.dates import resolve_period_dates
from kernel.errors import CommandError
from kernel.memory import store as memory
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
                except (AnalysisError, CommandError) as exc:
                    # Bob's own messages are safe to show; the SDK hides any other exception's text.
                    raise ToolError(getattr(exc, "message", None) or str(exc)) from None
                except SystemExit as exc:
                    raise ToolError(f"the tool stopped (exit {exc.code})") from None
            register(answer)
            return function

        return decorate


server = BobToolServer(
    "bob",
    instructions=(
        "bob_resolve_dates and the scheduling tools are Bob's own. The data catalogue, prepare, analyze, "
        "exploration, publish and decision tools work on Google Ads data for the Google Ads account in "
        "scope; use them only for Google Ads questions, and use a plugin's own commands for its data. "
        "Save to the client wiki only with bob_memory_save, and only after the user agrees. "
        "Use the scheduling tools only for Bob JTBD jobs in the authenticated Chat. Never create an "
        "external Codex, ChatGPT, Page, Space, or operating-system automation."
    ),
)
PREPARED: dict[str, PreparedDataset] = {}
RESULTS: dict[str, AnalysisResult] = {}
METHODS: dict[str, dict] = {}
OBSOLETE_ADHOC_DATASETS = {"adgroup_network_period"}


def preparation_error(code: str, message: object) -> dict[str, object]:
    """Return a bounded, path-safe preparation failure as normal MCP content."""
    clean = re.sub(r"(?:/[^\s:]+)+", "[internal path]", str(message)).strip()
    return {"ok": False, "error": {"code": code, "message": clean[:600]}}


def _resolve_sources(sources: dict[str, str]) -> dict[str, PreparedDataset]:
    resolved: dict[str, PreparedDataset] = {}
    for alias, handle in sources.items():
        if not alias.strip() or handle not in PREPARED:
            raise AnalysisError("analysis references an unknown dataset handle")
        resolved[alias] = PREPARED[handle]
    return resolved


@server.tool(name="bob_resolve_dates", structured_output=True)
def bob_resolve_dates(period: str = "", from_date: str = "", to_date: str = "") -> dict[str, object]:
    """Resolve a Bob date alias or validate one explicit inclusive date window."""
    if from_date or to_date:
        if not from_date or not to_date:
            raise AnalysisError("both from_date and to_date are required for a custom period")
        try:
            start, end = dt.date.fromisoformat(from_date), dt.date.fromisoformat(to_date)
        except ValueError as exc:
            raise AnalysisError("dates must use YYYY-MM-DD") from exc
        if start > end:
            raise AnalysisError("from_date must not be after to_date")
        windows = [(start, end)]
    elif period.strip():
        windows = resolve_period_dates(period)
    else:
        raise AnalysisError("provide a period alias or an explicit date window")
    return {"windows": [{"from": start.isoformat(), "to": end.isoformat()} for start, end in windows]}


@server.tool(name="bob_data_catalog", structured_output=True)
def bob_data_catalog() -> dict[str, object]:
    """List the registered Google Ads datasets, dimensions, metrics, operations, and limits."""
    return catalog()


@server.tool(name="bob_prepare_data", structured_output=True)
def bob_prepare_data(
    dataset: str,
    from_date: str,
    to_date: str,
    reason: str,
    question: str,
) -> dict[str, object]:
    """Prepare one registered Google Ads dataset for the account in scope, fetching only when absent."""
    if dataset in OBSOLETE_ADHOC_DATASETS:
        return preparation_error(
            "DATASET_UNAVAILABLE",
            "This ad-group dataset is unavailable for ad-hoc analysis; use the registered primary-conversion dataset.",
        )
    handle = f"dataset-{uuid.uuid4().hex}"
    try:
        prepared, response = prepare_dataset(dataset, from_date, to_date, reason, question, handle)
    except AnalysisError as exc:
        return preparation_error("DATA_PREPARATION_FAILED", exc)
    PREPARED[handle] = prepared
    return response


@server.tool(name="bob_analyze", structured_output=True)
def bob_analyze(
    analysis_name: str,
    sources: dict[str, str],
    operations: list[dict[str, object]],
    final_table: str,
) -> dict[str, object]:
    """Run a validated operation graph over prepared Google Ads datasets for the account in scope."""
    result_handle = f"result-{uuid.uuid4().hex}"
    try:
        result = run_analysis(analysis_name, _resolve_sources(sources), operations, final_table, result_handle)
    except AnalysisError as exc:
        return preparation_error("ANALYSIS_VALIDATION_FAILED", exc)
    RESULTS[result_handle] = result
    METHODS[result_handle] = {"sources": sources, "operations": operations, "final_table": final_table}
    return {
        "analysis_marker": {"type": "custom_analysis", "analysis_name": result.analysis_name},
        "result_handle": result.handle,
        "method_summary": result.method_summary,
        "columns": list(result.columns),
        "row_count": len(result.rows),
        "preview": list(result.rows[:MAX_PREVIEW_ROWS]),
        "preview_truncated": len(result.rows) > MAX_PREVIEW_ROWS,
    }


@server.tool(name="bob_materialize_exploration", structured_output=True)
def bob_materialize_exploration(sources: dict[str, str]) -> dict[str, object]:
    """Materialize prepared Google Ads tables for a Codex-sandboxed Pandas exploration."""
    try:
        return materialize_sources(_resolve_sources(sources))
    except AnalysisError as exc:
        return preparation_error("EXPLORATION_MATERIALIZATION_FAILED", exc)


@server.tool(name="bob_verify_exploration", structured_output=True)
def bob_verify_exploration(analysis_name: str, sources: dict[str, str], code_file: str,
                           result_file: str, method_summary: str) -> dict[str, object]:
    """Verify the saved result of a confirmed Codex-sandboxed Pandas exploration."""
    result_handle = f"result-{uuid.uuid4().hex}"
    try:
        result, sanity = verify_exploration(
            analysis_name, _resolve_sources(sources), code_file, result_file, method_summary, result_handle,
        )
    except AnalysisError as exc:
        return preparation_error("EXPLORATION_VALIDATION_FAILED", exc)
    RESULTS[result_handle] = result
    METHODS[result_handle] = {"sources": sources, "exploration_code": code_file,
                              "result_file": result_file, "method_summary": method_summary}
    return {
        "analysis_marker": {"type": "custom_analysis", "analysis_name": result.analysis_name},
        "result_handle": result_handle,
        "method_summary": result.method_summary,
        "columns": list(result.columns),
        "row_count": len(result.rows),
        "preview": list(result.rows[:MAX_PREVIEW_ROWS]),
        "preview_truncated": len(result.rows) > MAX_PREVIEW_ROWS,
        "sanity": sanity,
        "disclaimer": "Custom exploratory analysis over verified selected-account data; review its assumptions before acting.",
    }


@server.tool(name="bob_publish_result", structured_output=True)
def bob_publish_result(
    result_handle: str,
    title: str,
    output_format: str,
    user_confirmed: bool,
) -> dict[str, object]:
    """Publish a confirmed result as Google Ads Markdown or CSV."""
    if not user_confirmed:
        raise AnalysisError("explicit user confirmation is required before publishing")
    result = RESULTS.get(result_handle)
    if result is None:
        raise AnalysisError("unknown or expired result handle")
    return publish_result(result, title, output_format)


@server.tool(name="bob_record_decision", structured_output=True)
def bob_record_decision(decision: dict[str, object], result_handles: list[str]) -> dict[str, object]:
    """Persist a recommendation and immutable copies of cited analysis inputs/outputs."""
    import json
    from dataclasses import asdict
    from packages.google_ads.tools.performance.adhoc_data import selected_account
    from lib.bob.platform.core import STATE_ROOT
    from kernel.memory.decisions.records import record
    account, profile = selected_account()
    decision = dict(decision)
    decision.setdefault('goals', profile.get('goals', {}))
    decision.setdefault('primary_goal', profile.get('primary_goal', 'in_app_conversions'))
    evidence = list(decision.get("evidence", []))
    if any(handle not in RESULTS for handle in result_handles):
        raise AnalysisError("decision cites an unknown result")
    directory = STATE_ROOT / 'data' / 'processed' / account / 'analysis'
    directory.mkdir(parents=True, exist_ok=True)
    for handle in result_handles:
        method = METHODS.get(handle, {})
        target = directory / f'{handle}.json'
        sources = {alias: asdict(source) for alias, source in _resolve_sources(method.get('sources', {})).items()}
        target.write_text(json.dumps({"result": asdict(RESULTS[handle]), "inputs": sources,
                                      "method": method}, allow_nan=False))
        evidence.append({"source": str(target.relative_to(STATE_ROOT)), "operation": method})
    return record(STATE_ROOT, account, dict(decision, evidence=evidence))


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


@server.tool(name="bob_plugin_run", structured_output=True)
def bob_plugin_run(plugin: str, command: str) -> dict[str, object]:
    """Run an uploaded plugin: always use this, not ./bob run in the shell, so it gets the keys its Admin
    entered (you never see them), its libraries and its network. command: what follows `./bob run <plugin>`,
    i.e. a command from its listing, or its code as its docs write it (e.g. `python -m growthos compare --top
    10`), plus `--resource NAME` / `--for NAME` when needed. Files in this conversation named as options are
    handed to it. Returns its output and exit code; a result it saves goes to the wiki."""
    import argparse
    import contextlib
    import io
    import os
    import shlex
    from pathlib import Path

    from kernel.runtime import cli

    words = shlex.split(command or "")
    if not plugin or not words:
        raise ToolError("give the plugin's name and the command to run")
    exploration = os.environ.get("BOB_EXPLORATION_DIR", "")
    workspace = Path(exploration).parent if exploration else Path.cwd()
    out, err = io.StringIO(), io.StringIO()
    with contextlib.chdir(workspace), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.run_package_command(argparse.Namespace(package_name=plugin, package_command=words[0],
                                                          list=False, args=words[1:]))
    return {"exit_code": code, "output": out.getvalue()[-20000:], "error": err.getvalue()[-8000:]}


@server.tool(name="bob_make_live", structured_output=True)
def bob_make_live(plugin: str, command: str, plan: str, approval_hash: str, resource: str = "") -> dict[str, object]:
    """Make an approved proposal live on its platform (any plugin that changes things). Call it only after the
    user's own message approved the exact changes you showed them. command: the plugin's apply command, e.g.
    bid-budget-apply. plan: the proposal file in this conversation. approval_hash: the plan_hash its propose or
    validate step printed for those exact changes. resource: the account, when the plugin has several here.
    Bob checks the approval and the user's permission, runs the plugin with the user's own sign-in, and records
    each change's receipt in the plan and on its decision. Report the receipts as they are: live, held or failed."""
    import os
    from pathlib import Path

    from kernel.runtime.make_live import MakeLiveError, Request, make_live

    exploration = os.environ.get("BOB_EXPLORATION_DIR", "")
    workspace = Path(exploration).parent if exploration else Path.cwd()
    try:
        with contextlib.chdir(workspace):
            return make_live(Request(plugin, command, plan, approval_hash, resource), dict(os.environ))
    except MakeLiveError as exc:
        raise ToolError(f"nothing was sent: {exc}") from None


def apply_commands() -> dict[str, dict[str, list[str]]]:
    """Each built-in plugin's apply commands that run as `./bob` (named `*-apply` in its package.yaml), as the
    ./bob words they run: {"google-ads": {"creative-copy-apply": ["creative-copy-apply"]}}. A plugin whose
    commands run in its own sandbox (`python ...`, e.g. Meta Ads) reaches the internet through bob_plugin_run."""
    import shlex
    from pathlib import Path

    import yaml

    found: dict[str, dict[str, list[str]]] = {}
    for path in sorted((Path(__file__).resolve().parents[3] / "packages").glob("*/package.yaml")):
        manifest = yaml.safe_load(path.read_text()) or {}
        commands = {name: words[1:] for name, template in (manifest.get("commands") or {}).items()
                    if name.endswith("-apply") and (words := shlex.split(str(template)))[:1] == ["bob"]}
        if commands:
            found[str(manifest.get("name") or path.parent.name)] = commands
    return found


@server.tool(name="bob_apply", structured_output=True)
def bob_apply(plugin: str, command: str, user_approved: bool = False) -> dict[str, object]:
    """Make an approved change live on an ad platform: always use this, never ./bob in the shell, which has no
    internet. command: the apply command and its options as the plugin's docs give them, e.g.
    `creative-copy-apply --plan wiki/<id>/action-items/x.yaml`. user_approved: true only when the user's own
    message approved the exact changes you showed them; it answers the command's approval prompt. The command
    itself checks the approved plan and the user's permission on the account."""
    import os
    import shlex
    import subprocess
    import sys
    from pathlib import Path

    words = shlex.split(command or "")
    commands = apply_commands().get(plugin or "", {})
    if not words or words[0] not in commands:
        known = ", ".join(f"{name}: {', '.join(cmds)}" for name, cmds in apply_commands().items()) or "none"
        raise ToolError(f"not an apply command of {plugin or 'that plugin'}; apply commands are {known}")
    if not user_approved:
        raise ToolError("show the user the exact changes and wait for their approval, then call again with "
                        "user_approved true")
    exploration = os.environ.get("BOB_EXPLORATION_DIR", "")
    workspace = Path(exploration).parent if exploration else Path.cwd()
    root = Path(__file__).resolve().parents[3]
    try:
        done = subprocess.run([sys.executable, str(root / "lib" / "datapull.py"), *commands[words[0]], *words[1:]],
                              cwd=workspace, input="y\n", capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise ToolError("the apply command did not finish within 30 minutes") from None
    if done.returncode:
        raise ToolError(f"the apply command failed (exit {done.returncode}):\n{(done.stderr or done.stdout)[-6000:]}")
    return {"exit_code": 0, "output": done.stdout[-20000:], "error": done.stderr[-4000:]}


@server.tool(name="bob_plugin_submit", structured_output=True)
def bob_plugin_submit(folder: str, source: str = "", review: str = "") -> dict[str, object]:
    """Submit a plugin folder in the workspace (Plugin Builder). Bob checks it, installs its libraries, runs
    its test (or each command once on its sample data), and makes it a personal plugin: only this user can
    use it, with no internet or keys, until their Admin approves it for the client. On problems, nothing is
    submitted; fix them and submit again. folder: a path relative to the workspace. source: where it came
    from when fetched, e.g. https://github.com/owner/repo@<commit>. review: your summary for the Admin, in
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
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
