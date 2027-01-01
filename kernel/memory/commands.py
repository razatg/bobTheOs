"""Bob's decision journal, for any plugin's resource: `./bob decision`. A decision belongs to one resource of this
conversation (an ad account, a dataset): the one named with --resource (its name or own id), else the only one,
(kernel.runtime.cli.pick_resource). `bob_search` finds them again.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path

from kernel.dates import today
from kernel.memory.decisions import records
from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime.cli import (ENV_RESOURCE, declared_commands, manifest_path,
                                packages_in_conversation, pick_resource, run_captured)
from kernel.runtime.run import RunError

APP_ROOT = Path(__file__).resolve().parents[2]


def state_root(environment=None) -> Path:
    environment = os.environ if environment is None else environment
    return Path(environment.get("BOB_STATE_ROOT") or APP_ROOT).expanduser().resolve()


def conversation_resource(wanted: str | None = None, environment=None) -> dict:
    """The resource of this conversation a memory command is for, whichever plugin it belongs to: its plugin,
    name, wiki folder, settings and goals. RunError when there is none or it is unclear."""
    environment = os.environ if environment is None else environment
    packages = {name: package for name, package in (packages_in_conversation(environment) or {}).items()
                if package.get("resources")}
    wanted = wanted or environment.get(ENV_RESOURCE) or None
    plugin = _plugin_of(packages, wanted)
    package = packages[plugin]
    name = pick_resource(plugin, package, wanted)
    info = (package.get("resource_info") or {}).get(name) or {}
    folder = str(info.get("wiki_folder") or "")
    if not folder:
        raise RunError(f"{name} has no wiki folder in this conversation")
    return {"plugin": plugin, "name": name, "folder": folder, "settings": dict(info.get("settings") or {}),
            "goals": dict(info.get("goals") or {}), "data": str(Path(package["resources"][name]) / "data")}


def _plugin_of(packages: dict, wanted: str | None) -> str:
    """The one plugin whose resources hold the one wanted, or the only plugin with resources."""
    candidates = [name for name, package in packages.items() if not wanted or _has(package, wanted)]
    if not candidates:
        raise RunError(f"no resource '{wanted}' in this conversation" if wanted else "no resource in this conversation")
    if len(candidates) > 1:
        raise RunError(f"name the resource with --resource; this conversation has resources of {', '.join(sorted(candidates))}")
    return candidates[0]


def _has(package: dict, wanted: str) -> bool:
    try:
        pick_resource("", package, wanted)
    except RunError:
        return False
    return True


def register_commands(sub) -> None:
    decisions = sub.add_parser("decision", help="record, recall, link or review a decision")
    decisions.set_defaults(func=_decision)
    actions = decisions.add_subparsers(dest="action", required=True)
    for name in ("record", "show", "link", "review", "respond"):
        action = actions.add_parser(name)
        action.add_argument("--resource", "--account", dest="resource")
        if name != "record":
            action.add_argument("id")
        if name == "record":
            action.add_argument("--input", required=True, help="JSON record or execution receipt")
        if name == "link":
            action.add_argument("--input", required=True, help="actual execution receipt JSON")
        if name == "review":
            action.add_argument("--source", required=True, help="exact-window processed CSV relative to state root")
            action.add_argument("--maturity-days", type=int, default=None)
            action.add_argument("--confounder", action="append", default=[])
        if name == "respond":
            action.add_argument("--response", choices=["approved", "rejected", "overridden"], required=True)
            action.add_argument("--note", default="")
        action.set_defaults(func=_decision)


def _print(output) -> None:
    print(json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False))


def _resource(args) -> dict:
    try:
        return conversation_resource(getattr(args, "resource", None))
    except RunError as exc:
        raise SystemExit(f"bob: {exc}") from exc


def _decision(args) -> None:
    resource, root = _resource(args), state_root()
    _print(decision(args, resource, root))


def decision(args, resource: dict, root: Path) -> dict:
    folder = resource["folder"]
    if args.action == "record":
        return record_decision(resource, json.loads(Path(args.input).read_text()), root)
    if args.action == "respond":
        return records.update(root, folder, args.id, "human", {
            "response": args.response, "note": args.note, "at": dt.datetime.now(dt.timezone.utc).isoformat()})
    if args.action == "show":
        return records.get(root, folder, args.id)
    if args.action == "link":
        return records.update(root, folder, args.id, "execution", json.loads(Path(args.input).read_text()))
    from kernel.memory.decisions.review import review
    data = Path(resource["data"]) if resource.get("data") else None
    source = args.source if not data or Path(args.source).is_absolute() or not (data / args.source).is_file() \
        else str(data / args.source)
    return review(root, folder, args.id, source, on_date=today(), measure=_measure(resource),
                  maturity_days=args.maturity_days, confounders=args.confounder, data_dir=data)


def record_decision(resource: dict, payload: dict, root: Path | None = None) -> dict:
    """A decision in the resource's journal: its goals and settings by default, evidence from its wiki or data
    folder, a prediction about a metric its plugin measures."""
    payload = dict(payload)
    payload.setdefault("goals", resource["goals"])
    payload.setdefault("settings", resource["settings"])
    data = Path(resource["data"]) if resource.get("data") else None
    names = _metrics(resource).get("names")
    return records.record(root or state_root(), resource["folder"], payload, data_dir=data,
                          metrics=tuple(names) if names else None)


def _metrics(resource: dict) -> dict:
    package = (packages_in_conversation() or {}).get(resource.get("plugin", "")) or {}
    try:
        return dict(load_manifest_text(manifest_path(package).read_text()).metrics) if package else {}
    except (OSError, ManifestError):
        return {}


def _measure(resource: dict):
    """How the review measures a prediction: the plugin's metrics command over the evidence file, for the
    prediction's entity and window. Returns (value or None, rows it covered)."""
    command = _metrics(resource).get("command")

    def measure(path: Path, start: dt.date, end: dt.date, entity: dict, metric: str, goal: str):
        if not command:
            raise ValueError(f"{resource.get('plugin')} measures no metrics, so its decisions cannot be reviewed")
        code, out, err = run_captured(resource["plugin"], command, [
            "--resource", resource["name"], "--rows", str(path), "--from", str(start), "--to", str(end),
            "--entity", json.dumps(entity), "--metrics", metric, "--goal", goal])
        try:
            answer = json.JSONDecoder().raw_decode(out.strip())[0] if code == 0 else None
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise ValueError((err or out).strip()[-800:] or f"{command} failed (exit {code})")
        value = (answer.get("values") or {}).get(metric)
        return (None if value is None else float(value)), int(answer.get("rows") or 0)

    return measure
