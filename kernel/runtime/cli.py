"""`./bob run <package> <command> [options]` inside a package conversation."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.runtime.run import ResourcePaths, RunError, default_sandbox, run_command

ENV_HOME = "BOB_PACKAGE_HOME"
ENV_PYTHON = "BOB_PACKAGE_PYTHON"
ENV_RESOURCE = "BOB_RESOURCE_DIR"


def register_commands(sub) -> None:
    parser = sub.add_parser("run", help="run a command of the package in this conversation")
    parser.add_argument("package_name", nargs="?", metavar="package", help="package name")
    parser.add_argument("package_command", nargs="?", metavar="command", help="command name from the package")
    parser.add_argument("--list", action="store_true", help="list the package's commands")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="options passed to the script")
    parser.set_defaults(func=run_cli)


def run_cli(args: argparse.Namespace) -> None:
    code = run_package_command(args)
    if code:
        raise SystemExit(code)


def run_package_command(args: argparse.Namespace) -> int:
    home, resource_dir = os.getenv(ENV_HOME, ""), os.getenv(ENV_RESOURCE, "")
    if not home or not resource_dir:
        print("./bob run works only in a conversation about a package resource.", file=sys.stderr)
        return 2
    try:
        manifest = load_manifest_text((Path(home) / "manifest.yaml").read_text())
    except (OSError, ManifestError) as exc:
        print(f"package manifest unavailable: {exc}", file=sys.stderr)
        return 2
    if args.list or not args.package_command:
        for name, template in manifest.commands.items():
            print(f"{manifest.name} {name}: {template}")
        return 0
    if args.package_name != manifest.name:
        print(f"this conversation uses package '{manifest.name}', not '{args.package_name}'", file=sys.stderr)
        return 2
    extra = [item for item in args.args if item != "--"]
    try:
        result = run_command(manifest, Path(home) / "package", ResourcePaths(Path(resource_dir)), args.package_command,
                             extra, python=os.getenv(ENV_PYTHON) or sys.executable, sandbox=default_sandbox())
    except RunError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.exit_code
