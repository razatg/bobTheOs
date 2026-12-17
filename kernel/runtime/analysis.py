"""Bob's analysis tools over any plugin's data: each step runs the plugin's own `analysis` command (package.yaml) in
its sandbox, `<command> <step> --request <JSON>`, and reads the one JSON object it prints.

Steps: catalog, prepare, analyze, materialize, verify, publish, evidence. The plugin keeps what a step made (prepared
datasets, results) in its resource's data folder, so a later step finds it by handle. The kernel adds what is the
same for every plugin: picking the plugin, writing an exploration's inputs into the conversation's workspace,
checking an exploration's files are there, and recording a decision with its evidence.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime.cli import manifest_path, packages_in_conversation, pick_resource, run_captured
from kernel.runtime.run import RunError

STEPS = ("catalog", "prepare", "analyze", "materialize", "verify", "publish", "evidence")


class AnalysisToolError(ValueError):
    """A message the agent can act on."""


def analysis_plugins(environment=None) -> dict[str, str]:
    """Each plugin in this conversation that declares an analysis command: {plugin: command}."""
    found = {}
    for name, package in (packages_in_conversation(environment) or {}).items():
        try:
            command = load_manifest_text(manifest_path(package).read_text()).analysis
        except (OSError, ManifestError):
            continue
        if command:
            found[name] = command
    return found


def pick_plugin(plugin: str = "", environment=None) -> tuple[str, str]:
    plugins = analysis_plugins(environment)
    if plugin:
        if plugin not in plugins:
            raise AnalysisToolError(f"{plugin} has no analysis tools in this conversation; plugins that do: "
                                    f"{', '.join(sorted(plugins)) or 'none'}")
        return plugin, plugins[plugin]
    if len(plugins) == 1:
        return next(iter(plugins.items()))
    raise AnalysisToolError("name the plugin; plugins here with analysis tools: "
                            f"{', '.join(sorted(plugins)) or 'none'}")


def run_step(step: str, request: dict, *, plugin: str = "", resource: str = "", extra: list[str] | None = None,
             workspace: Path | None = None) -> dict:
    """One step, as the plugin answered it (a JSON object). AnalysisToolError when the run failed."""
    import contextlib

    name, command = pick_plugin(plugin)
    words = [step, "--request", json.dumps(request, allow_nan=False), *(extra or [])]
    if resource:
        words += ["--resource", resource]
    with contextlib.chdir(workspace or Path.cwd()):
        code, out, err = run_captured(name, command, words)
    answer = _json_object(out)
    if code != 0 or answer is None:
        raise AnalysisToolError(f"{name}'s {command} {step} failed (exit {code}): {(err or out).strip()[-800:]}")
    if step == "publish":   # the kernel saved the page the run left; the answer carries its link
        link = re.search(r"^Saved to the wiki: (.+)$", out, re.M)
        if link:
            answer["link"] = link.group(1)
    return answer


def materialize(sources: dict[str, str], *, plugin: str = "", resource: str = "", environment=None) -> dict:
    """The prepared rows of each source as `inputs/<alias>.json` in the conversation's exploration folder. The plugin
    writes each table in its resource's data folder and names the files (paths in that folder)."""
    root = exploration_root(environment)
    answer = run_step("materialize", {"sources": sources}, plugin=plugin, resource=resource, workspace=root.parent)
    if "table_files" not in answer:
        return answer
    data = Path(_resource_data(pick_plugin(plugin, environment)[0], resource, environment)).resolve()
    inputs = root / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    files = {}
    for alias, relative in answer["table_files"].items():
        if not str(alias).replace("_", "").replace("-", "").isalnum():
            raise AnalysisToolError("source names may use letters, digits, - and _")
        source = (data / str(relative)).resolve()
        if not source.is_relative_to(data) or not source.is_file():
            raise AnalysisToolError("the plugin named a table outside its data folder")
        target = inputs / f"{alias}.json"
        target.write_bytes(source.read_bytes())
        files[alias] = str(Path(root.name) / target.relative_to(root))
    return {"inputs": files, "rows": answer.get("rows") or {}}


def verify(request: dict, *, plugin: str = "", resource: str = "", environment=None) -> dict:
    """The plugin's checks on an exploration's code and result, which must be files directly in the exploration
    folder."""
    root = exploration_root(environment)
    code = exploration_file(root, str(request.get("code_file", "")), ".py")
    result = exploration_file(root, str(request.get("result_file", "")), ".json")
    return run_step("verify", request, plugin=plugin, resource=resource, workspace=root.parent,
                    extra=["--code", str(code), "--result", str(result)])


def record_decision(decision: dict, result_handles: list[str], *, plugin: str = "", resource: str = "",
                    environment=None) -> dict:
    """The decision, recorded in the resource's journal with the cited results as its evidence."""
    from kernel.memory.commands import conversation_resource, record_decision as record

    name, _ = pick_plugin(plugin, environment)
    answer = run_step("evidence", {"result_handles": list(result_handles)}, plugin=name, resource=resource)
    if "evidence" not in answer:
        raise AnalysisToolError(str(answer.get("error") or answer))
    where = conversation_resource(resource or _default_resource(name, environment), environment)
    data = Path(where["data"])
    decision = dict(decision)
    decision.setdefault("goals", answer.get("goals") or where["goals"])
    if answer.get("primary_goal"):
        decision.setdefault("primary_goal", answer["primary_goal"])
    decision["evidence"] = list(decision.get("evidence") or []) + [
        {"source": str(data / item["source"]), "operation": item.get("operation") or {}} for item in answer["evidence"]]
    return record(where, decision)


def exploration_root(environment=None) -> Path:
    environment = os.environ if environment is None else environment
    raw = environment.get("BOB_EXPLORATION_DIR", "")
    if not raw:
        raise AnalysisToolError("exploration workspace is unavailable")
    root = Path(raw).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def exploration_file(root: Path, relative: str, suffix: str) -> Path:
    candidate = (root / relative).resolve()
    if candidate.parent != root or candidate.suffix != suffix or not candidate.is_file():
        raise AnalysisToolError(f"{relative or 'the file'} must be a {suffix} file directly in {root.name}/ (name it without "
                                "the folder)")
    return candidate


def _resource_data(plugin: str, resource: str = "", environment=None) -> str:
    package = (packages_in_conversation(environment) or {}).get(plugin) or {}
    try:
        name = pick_resource(plugin, package, resource or None)
    except RunError as exc:
        raise AnalysisToolError(str(exc)) from None
    return str(Path(package["resources"][name]) / "data")


def _default_resource(plugin: str, environment=None) -> str:
    package = (packages_in_conversation(environment) or {}).get(plugin) or {}
    try:
        return pick_resource(plugin, package)
    except RunError as exc:
        raise AnalysisToolError(str(exc)) from None


def _json_object(text: str) -> dict | None:
    """The last line of output that is a JSON object (a plugin may print progress before it)."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return None
