"""Kernel commands in a conversation: `./bob run <package> <command> [--resource NAME] [options]` and
`./bob ledger`.

The conversation's uploaded packages and their resources are listed in the JSON file named by
BOB_PACKAGES_FILE (written by the gateway for each turn; an `engineered` one, which runs as Bob's own commands,
is there only for kernel.runtime.make_live):
    {"irf": {"home": ".../packages/<id>", "python": "...", "resources": {"IRF India": ".../resources/<c>/<r>"},
             "resource_info": {"IRF India": {"external_id": "...", "settings": {...}}}, "focus": "IRF India"}}

A command is for one resource: the one it names, else the only one, else the one the chat is focused on
(pick_resource). Bob never guesses between several.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime import handover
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


def run_package_command(args: argparse.Namespace) -> int:
    packages = packages_in_conversation()
    if packages is None:
        print("./bob run works only in a conversation with uploaded packages.", file=sys.stderr)
        return 2
    if args.list or not args.package_command:
        return _list(packages, args.package_name)
    try:
        package, resource_name, extra, target = _resolve(args, packages)
        if package.get("engineered"):
            raise RunError(f"{args.package_name} runs as Bob's own commands (./bob <command>); its changes go live "
                           "with the bob_make_live tool")
        manifest = load_manifest_text(manifest_path(package).read_text())
        if manifest.secrets and not package.get("personal") and not os.environ.get(handover.ENV_CONNECTIONS):
            raise RunError(f"{manifest.name} needs the keys its Admin entered, which only Bob's tools can hand over: "
                           f"run it with the bob_plugin_run tool (plugin {manifest.name}), not ./bob run in the shell")
        resource = ResourcePaths(Path(package["resources"][resource_name]))
        handed = handover.prepare(manifest, resource, extra, personal=bool(package.get("personal")),
                                  resource_info=(package.get("resource_info") or {}).get(resource_name))
    except (OSError, ManifestError, RunError, handover.HandoverError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        result = run_command(manifest, package_dir(package), resource, args.package_command, handed.args,
                             python=package.get("python") or sys.executable, sandbox=default_sandbox(),
                             extras=handed.extras)
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        if result.exit_code == 0:
            _save_result(manifest, args.package_command, resource_name, handed, target,
                         counts=manifest.resources and not package.get("personal"))
    except (RunError, handover.HandoverError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        handed.close()
    return result.exit_code


def manifest_path(package: dict) -> Path:
    """An uploaded plugin's live manifest sits in its home; a built-in one names its package.yaml."""
    return Path(package.get("manifest") or Path(package["home"]) / "manifest.yaml")


def package_dir(package: dict) -> Path:
    return Path(package.get("package_dir") or Path(package["home"]) / "package")


def _resolve(args: argparse.Namespace, packages: dict[str, dict]) -> tuple[dict, str, list[str], str | None]:
    """The package, its resource, the plugin's own arguments and the --for target; RunError when unclear."""
    package = packages.get(args.package_name or "")
    if not package:
        raise RunError(f"package '{args.package_name}' is not in this conversation; available: "
                       f"{', '.join(packages) or 'none'}")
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
    """The resource of this conversation a command of `plugin` is for (pick_resource): its name, own id and
    settings. None when the conversation has none for that plugin."""
    package = (packages_in_conversation(environment) or {}).get(plugin)
    if not package or not package.get("resources"):
        return None
    name = pick_resource(plugin, package, wanted)
    info = (package.get("resource_info") or {}).get(name) or {}
    return {"name": name, "external_id": str(info.get("external_id", "")), "settings": dict(info.get("settings") or {})}


def _save_result(manifest, command: str, resource_name: str, handed: handover.Handover, target: str | None,
                 counts: bool = True) -> None:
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
    print(f"\nSaved to the wiki: {saved['link']}")
    if saved.get("folder"):
        print(f"Its files, for you to look at: {saved['folder']}")
        print("Links to share them (a page link is not a file link; a CSV opens in Excel or any spreadsheet app):")
        for name, link in saved["files"].items():
            print(f"  {name}: {link}")


def packages_in_conversation(environment: dict[str, str] | None = None) -> dict[str, dict] | None:
    path = (os.environ if environment is None else environment).get(ENV_PACKAGES, "")
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _list(packages: dict[str, dict], only: str | None) -> int:
    for name, package in packages.items():
        if (only and name != only) or package.get("engineered"):
            continue
        try:
            manifest = load_manifest_text(manifest_path(package).read_text())
        except (OSError, ManifestError) as exc:
            print(f"{name}: manifest unavailable ({exc})", file=sys.stderr)
            continue
        print(f"{name} — resources: {', '.join(package['resources'])}")
        for command, template in manifest.commands.items():
            print(f"  {name} {command}: {template}")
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
