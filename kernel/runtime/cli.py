"""Kernel commands in a conversation: `./bob run <package> <command> [--resource NAME] [options]` and
`./bob ledger`.

The conversation's plugins and their resources are listed in the JSON file named by BOB_PACKAGES_FILE (written by
the gateway for each turn; a built-in plugin names its `package_dir` and `manifest` instead of a `home`):
    {"irf": {"home": ".../packages/<id>", "python": "...", "resources": {"IRF India": ".../resources/<c>/<r>"},
             "resource_info": {"IRF India": {"external_id": "...", "wiki_folder": "...", "settings": {...},
                                             "goals": {...}}}, "focus": "IRF India"}}

A command is for one resource: the one it names, else the only one, else the one the chat is focused on
(pick_resource). Bob never guesses between several.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime import handover, saved_tables
from kernel.runtime.run import ResourcePaths, RunError, default_sandbox, run_command

ENV_PACKAGES = "BOB_PACKAGES_FILE"
ENV_RESOURCE = "BOB_RESOURCE"   # the resource a built-in command is for, when it names one (./bob --resource)


def register_commands(sub) -> None:
    parser = sub.add_parser("run", help="run a command of an uploaded package in this conversation")
    parser.add_argument("package_name", nargs="?", metavar="package", help="package name")
    parser.add_argument("package_command", nargs="?", metavar="command", help="command name from the package")
    parser.add_argument("--list", action="store_true", help="list the packages' commands and resources")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="--resource NAME, then options passed to the script")
    parser.set_defaults(func=run_cli)
    ledger = sub.add_parser("ledger", help="what was found, proposed, approved, applied and reviewed for this client")
    ledger.add_argument("--kind", action="append", choices=("finding", "proposal", "approval", "receipt", "review"),
                        help="only these post types (repeatable); default all")
    ledger.add_argument("--days", type=int, default=30, help="look back this many days (default 30)")
    ledger.add_argument("--limit", type=int, default=50)
    ledger.set_defaults(func=ledger_cli)
    resources = sub.add_parser("resources", help="the resources of each plugin in this chat; the default one is marked")
    resources.add_argument("plugin", nargs="?", help="only this plugin")
    resources.set_defaults(func=resources_cli)


def resources_cli(args: argparse.Namespace) -> None:
    """Each plugin's resources in this chat, with its own id; the one its commands use when none is named is
    marked (pick_resource)."""
    packages = packages_in_conversation() or {}
    shown = {name: package for name, package in packages.items()
             if package.get("resources") and (not args.plugin or name == args.plugin)}
    if not shown:
        print("No resources in this chat. Your Admin adds them on the client's PLUGINS page.")
        return
    for plugin, package in shown.items():
        try:
            default = pick_resource(plugin, package)
        except RunError:
            default = ""
        info = package.get("resource_info") or {}
        print(f"\n{plugin}")
        for name in package["resources"]:
            marker = "[DEFAULT]" if name == default else ""
            print(f"  {marker:<9}  {name[:40]:<40}  {(info.get(name) or {}).get('external_id', '')}")
        if not default:
            print(f"  No default: add --resource NAME to {plugin}'s commands.")
    print()


def run_declared(argv: list[str]) -> int | None:
    """`./bob <command> ...` for a command a plugin in this chat declares: the same as `./bob run <plugin> <command>
    ...`. None when no plugin here declares it; when two do, Bob asks which."""
    packages = packages_in_conversation() or {}
    owners = sorted(name for name, package in packages.items() if argv[0] in declared_commands(package))
    if not owners:
        return None
    if len(owners) > 1:
        print(f"{argv[0]} is a command of {', '.join(owners)}: run it as ./bob run <plugin> {argv[0]}", file=sys.stderr)
        return 2
    return run_package_command(argparse.Namespace(package_name=owners[0], package_command=argv[0], list=False,
                                                  args=argv[1:]))


def declared_commands(package: dict) -> dict[str, str]:
    try:
        return dict(load_manifest_text(manifest_path(package).read_text()).commands)
    except (OSError, ManifestError):
        return {}


def run_captured(plugin: str, command: str, words: list[str]) -> tuple[int, str, str]:
    """A plugin command run as `./bob run` runs it, with what it printed."""
    import contextlib
    import io

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = run_package_command(argparse.Namespace(package_name=plugin, package_command=command, list=False,
                                                      args=words), saved=[])
    return code, out.getvalue(), err.getvalue()


def run_cli(args: argparse.Namespace) -> None:
    code = run_package_command(args)
    if code:
        raise SystemExit(code)


def ledger_cli(args: argparse.Namespace) -> None:
    from datetime import datetime, timedelta, timezone

    from kernel.memory.ledger import PRECEDENCE, entries

    db, user, client = (os.getenv(key, "") for key in ("BOB_METADATA_DB", "BOB_SCHEDULE_USER_ID", "BOB_CLIENT_INSTANCE_ID"))
    if not (db and user and client):
        print("./bob ledger works only in a hosted conversation.", file=sys.stderr)
        raise SystemExit(2)
    since = (datetime.now(timezone.utc) - timedelta(days=max(args.days, 0))).isoformat()
    kinds = args.kind or [*PRECEDENCE, "approval"]
    found = entries(db, user, client, kinds=kinds, since=since, limit=args.limit)
    print(json.dumps({"since": since[:10], "posts": found}, indent=2, ensure_ascii=False))


def write_packages_file(path: Path, packages: dict[str, dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(packages, indent=2))
    return path


def run_package_command(args: argparse.Namespace, saved: list[str] | None = None, out: TextIO | None = None,
                        err: TextIO | None = None) -> int:
    """Runs it and prints what it printed, to `out` and `err` (the terminal when not given: a caller running several
    at once gives each its own). What it saved is described in `saved`, or on `err` without one: never in its
    output, which may be JSON."""
    out, err = out or sys.stdout, err or sys.stderr
    packages = packages_in_conversation()
    if packages is None:
        print("./bob run works only in a conversation with uploaded packages.", file=err)
        return 2
    if args.list or not args.package_command:
        return _list(packages, args.package_name, out, err)
    try:
        if args.package_command == "help":
            print(_help(args.package_name, packages, list(args.args or [])), file=out)
            return 0
        run = _prepared(args, packages)
    except (OSError, ManifestError, RunError, handover.HandoverError) as exc:
        print(str(exc), file=err)
        return 2
    try:
        return _ran(run, args, saved, out, err)
    except (RunError, handover.HandoverError) as exc:
        print(str(exc), file=err)
        return 2
    finally:
        run.handed.close()


@dataclass
class _Run:
    package: dict
    manifest: object
    resource: ResourcePaths
    resource_name: str
    target: str | None
    handed: handover.Handover


def _prepared(args: argparse.Namespace, packages: dict[str, dict]) -> _Run:
    """The plugin, its account and the files handed to it, once the command may run here."""
    from kernel.runtime.make_live import makes_changes

    package, resource_name, extra, target = _resolve(args, packages)
    manifest = load_manifest_text(manifest_path(package).read_text())
    if makes_changes(manifest.commands, args.package_command, list(args.args or [])):
        raise RunError(f"{args.package_command} makes changes live: it runs only through the bob_make_live tool, "
                       "after the user approved the exact proposal, and only for someone with READ & WRITE "
                       "access to the resource")
    if manifest.secrets and not package.get("personal") and not os.environ.get(handover.ENV_CONNECTIONS):
        raise RunError(f"{manifest.name} needs the keys its Admin entered, which only Bob's tools can hand over: "
                       f"run it with the bob_plugin_run tool (plugin {manifest.name}), not ./bob run in the shell")
    resource = ResourcePaths(Path(package["resources"][resource_name]))
    info = (package.get("resource_info") or {}).get(resource_name)
    handed = handover.prepare(manifest, resource, extra, personal=bool(package.get("personal")),
                              resource_info=dict(info, name=resource_name) if info is not None else None,
                              calls_out=manifest.calls_out(args.package_command, list(args.args or [])))
    return _Run(package, manifest, resource, resource_name, target, handed)


def _ran(run: _Run, args: argparse.Namespace, saved: list[str] | None, out: TextIO, err: TextIO) -> int:
    """Run it, print what it printed and what it saved, and keep its result."""
    manifest, package = run.manifest, run.package
    result = run_command(manifest, package_dir(package), run.resource, args.package_command, run.handed.args,
                         python=package.get("python") or sys.executable, sandbox=default_sandbox(),
                         extras=run.handed.extras)
    handover.note_sign_in_needed(manifest, run.handed, result.stderr, dict(os.environ))
    out.write(result.stdout)
    err.write(result.stderr)
    tables = saved_tables.describe(result.wrote, manifest.name, run.resource_name if manifest.resources else "",
                                   [args.package_command, *(args.args or [])])
    if tables and saved is None:
        print(tables, file=err)
    elif tables:
        saved.append(tables)
    if result.exit_code == 0:
        _save_result(manifest, args.package_command, run.resource_name, run.handed, run.target,
                     counts=manifest.resources and not package.get("personal"), out=out)
    return result.exit_code


def _help(plugin: str, packages: dict[str, dict], words: list[str]) -> str:
    """`help`: what the plugin's commands do. `help <command>`: one command and its options."""
    from kernel.runtime.workspace import command_help

    manifest = load_manifest_text(manifest_path(_package(plugin, packages)).read_text())
    unknown = [word for word in words if word not in manifest.commands]
    if unknown:
        raise RunError(f"{manifest.name} has no command {', '.join(unknown)}; it has: {', '.join(manifest.commands)}")
    return "".join(command_help(name, manifest.command_info.get(name, {}), options=bool(words))
                   for name in words or manifest.commands).rstrip()


def manifest_path(package: dict) -> Path:
    """An uploaded plugin's live manifest sits in its home; a built-in one names its package.yaml."""
    return Path(package.get("manifest") or Path(package["home"]) / "manifest.yaml")


def package_dir(package: dict) -> Path:
    return Path(package.get("package_dir") or Path(package["home"]) / "package")


def _package(name: str | None, packages: dict[str, dict]) -> dict:
    package = packages.get(name or "")
    if not package:
        raise RunError(f"package '{name}' is not in this conversation; available: {', '.join(packages) or 'none'}")
    return package


def _resolve(args: argparse.Namespace, packages: dict[str, dict]) -> tuple[dict, str, list[str], str | None]:
    """The package, its resource, the plugin's own arguments and the --for target; RunError when unclear."""
    package = _package(args.package_name, packages)
    extra, target = _split_option([item for item in args.args if item != "--"], "--for")
    extra, resource_name = _split_option(extra, "--resource")
    return package, pick_resource(args.package_name, package, resource_name), extra, target


def pick_resource(plugin: str, package: dict, wanted: str | None = None) -> str:
    """The resource a command is for: the one named (by name or its own id), else the only one, else the chat's
    focus. With several and none of these, RunError lists them: Bob never guesses."""
    resources = package.get("resources") or {}
    if wanted:
        key = str(wanted).replace("-", "")
        info = package.get("resource_info") or {}
        for name in resources:
            if name == wanted or str((info.get(name) or {}).get("external_id", "")).replace("-", "") == key:
                return name
        raise RunError(f"{plugin} has no resource '{wanted}' in this conversation; it has: "
                       f"{', '.join(resources) or 'none'}")
    if len(resources) == 1:
        return next(iter(resources))
    if package.get("focus") in resources:
        return str(package["focus"])
    raise RunError(f"name the resource with --resource; {plugin} has: {', '.join(resources) or 'none'}")


def conversation_resource(plugin: str, wanted: str | None = None, environment=None) -> dict | None:
    """The resource of this conversation a command of `plugin` is for (pick_resource): its name, own id,
    settings and goals. None when the conversation has none for that plugin."""
    package = (packages_in_conversation(environment) or {}).get(plugin)
    if not package or not package.get("resources"):
        return None
    name = pick_resource(plugin, package, wanted)
    info = (package.get("resource_info") or {}).get(name) or {}
    return {"name": name, "external_id": str(info.get("external_id", "")), "settings": dict(info.get("settings") or {}),
            "goals": dict(info.get("goals") or {})}


def plugin_environment(plugin: str, wanted: str | None = None, environment=None) -> dict[str, str]:
    """What a run of `plugin` is handed about this conversation's resource (pick_resource), for Bob's own tools
    that still run a plugin's code in their process: its name, own id, settings, goals and data folder. Empty when the conversation has none for that plugin, or it is unclear which."""
    environment = os.environ if environment is None else environment
    package = (packages_in_conversation(environment) or {}).get(plugin)
    if not package or not package.get("resources"):
        return {}
    try:
        name = pick_resource(plugin, package, wanted or environment.get(ENV_RESOURCE) or None)
    except RunError:
        return {}
    info = (package.get("resource_info") or {}).get(name) or {}
    data = Path(package["resources"][name]) / "data"
    data.mkdir(parents=True, exist_ok=True)
    found = {"BOB_DATA_DIR": str(data), "BOB_RESOURCE_NAME": name, "BOB_RESOURCE_ID": str(info.get("external_id", "")),
             "BOB_SETTINGS": json.dumps(info.get("settings") or {}, sort_keys=True),
             "BOB_GOALS": json.dumps(info.get("goals") or {}, sort_keys=True)}
    return found


def _save_result(manifest, command: str, resource_name: str, handed: handover.Handover, target: str | None,
                 counts: bool = True, out: TextIO | None = None) -> None:
    """The kernel saves what the command left in result.json; the plugin never writes Bob's memory."""
    from kernel.memory.provenance import run_provenance
    from kernel.memory.store import save_result
    from kernel.memory.wiki import MemoryError

    found = handover.result(handed)
    if not found:
        return
    provenance, names = run_provenance(dict(os.environ), manifest.name, command, resource_name,
                                       counts=counts, handed=handed.handed, target=target or "")
    try:
        saved = save_result(found, handed.extras.result_dir, provenance, names, dict(os.environ))
    except (MemoryError, OSError) as exc:
        raise handover.HandoverError(f"the result could not be saved to the wiki: {exc}") from exc
    out = out or sys.stdout
    print(f"\nSaved to the wiki: {saved['link']}", file=out)
    if saved.get("proposal"):
        print(f"It is a proposal: nothing is live. Show the user these changes; once they approve exactly these, call "
              f"bob_make_live with plan {saved['proposal']} and approval_hash {saved['approval_hash']} (keep the hash "
              "to yourself).", file=out)
        return
    if saved.get("folder"):
        print(f"Its files, for you to look at: {saved['folder']}", file=out)
        print("Links to share them (a page link is not a file link; a CSV opens in Excel or any spreadsheet app):",
              file=out)
        for name, link in saved["files"].items():
            print(f"  {name}: {link}", file=out)


def packages_in_conversation(environment: dict[str, str] | None = None) -> dict[str, dict] | None:
    path = (os.environ if environment is None else environment).get(ENV_PACKAGES, "")
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _list(packages: dict[str, dict], only: str | None, out: TextIO, err: TextIO) -> int:
    for name, package in packages.items():
        if only and name != only:
            continue
        try:
            manifest = load_manifest_text(manifest_path(package).read_text())
        except (OSError, ManifestError) as exc:
            print(f"{name}: manifest unavailable ({exc})", file=err)
            continue
        print(f"{name} — resources: {', '.join(package['resources'])}", file=out)
        for command, template in manifest.commands.items():
            print(f"  {name} {command}: {template}", file=out)
    return 0


def _split_option(items: list[str], option: str) -> tuple[list[str], str | None]:
    """Take a kernel option (--resource, --for) out of the plugin's arguments."""
    rest, name, index = [], None, 0
    while index < len(items):
        item = items[index]
        if item == option and index + 1 < len(items):
            name, index = items[index + 1], index + 2
            continue
        if item.startswith(option + "="):
            name = item.split("=", 1)[1]
        else:
            rest.append(item)
        index += 1
    return rest, name
