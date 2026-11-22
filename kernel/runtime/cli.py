"""`./bob run <package> <command> [--resource NAME] [options]` in a conversation.

The conversation's uploaded packages and their resources are listed in the JSON file named by
BOB_PACKAGES_FILE (written by the gateway for each turn):
    {"irf": {"home": ".../packages/<id>", "python": "...", "resources": {"IRF India": ".../resources/<c>/<r>"}}}
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime.run import ResourcePaths, RunError, default_sandbox, run_command

ENV_PACKAGES = "BOB_PACKAGES_FILE"


def register_commands(sub) -> None:
    parser = sub.add_parser("run", help="run a command of an uploaded package in this conversation")
    parser.add_argument("package_name", nargs="?", metavar="package", help="package name")
    parser.add_argument("package_command", nargs="?", metavar="command", help="command name from the package")
    parser.add_argument("--list", action="store_true", help="list the packages' commands and resources")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="--resource NAME, then options passed to the script")
    parser.set_defaults(func=run_cli)


def run_cli(args: argparse.Namespace) -> None:
    code = run_package_command(args)
    if code:
        raise SystemExit(code)


def write_packages_file(path: Path, packages: dict[str, dict[str, object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(packages, indent=2))
    return path


def run_package_command(args: argparse.Namespace) -> int:
    packages = _packages()
    if packages is None:
        print("./bob run works only in a conversation with uploaded packages.", file=sys.stderr)
        return 2
    if args.list or not args.package_command:
        return _list(packages, args.package_name)
    package = packages.get(args.package_name or "")
    if not package:
        print(f"package '{args.package_name}' is not in this conversation; available: {', '.join(packages) or 'none'}",
              file=sys.stderr)
        return 2
    extra, resource_name = _split_resource([item for item in args.args if item != "--"])
    resources = package["resources"]
    if resource_name is None and len(resources) == 1:
        resource_name = next(iter(resources))
    if resource_name not in resources:
        print(f"name the resource with --resource; {args.package_name} has: {', '.join(resources)}", file=sys.stderr)
        return 2
    try:
        manifest = load_manifest_text((Path(package["home"]) / "manifest.yaml").read_text())
        result = run_command(manifest, Path(package["home"]) / "package", ResourcePaths(Path(resources[resource_name])),
                             args.package_command, extra, python=package.get("python") or sys.executable,
                             sandbox=default_sandbox())
    except (OSError, ManifestError, RunError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.exit_code


def _packages() -> dict[str, dict] | None:
    path = os.getenv(ENV_PACKAGES, "")
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _list(packages: dict[str, dict], only: str | None) -> int:
    for name, package in packages.items():
        if only and name != only:
            continue
        try:
            manifest = load_manifest_text((Path(package["home"]) / "manifest.yaml").read_text())
        except (OSError, ManifestError) as exc:
            print(f"{name}: manifest unavailable ({exc})", file=sys.stderr)
            continue
        print(f"{name} — resources: {', '.join(package['resources'])}")
        for command, template in manifest.commands.items():
            print(f"  {name} {command}: {template}")
    return 0


def _split_resource(items: list[str]) -> tuple[list[str], str | None]:
    rest, name, index = [], None, 0
    while index < len(items):
        item = items[index]
        if item == "--resource" and index + 1 < len(items):
            name, index = items[index + 1], index + 2
            continue
        if item.startswith("--resource="):
            name = item.split("=", 1)[1]
        else:
            rest.append(item)
        index += 1
    return rest, name
