"""The door's own tools, beside Bob's tools (which pass through unchanged, server.door.server):

- bob_accounts: what this person can use here, and which of each plugin's commands run on their computer;
- bob_plugin_get: the approved plugin, to run its offline commands on their computer;
- bob_file_get / bob_file_put: files between Bob and their computer (pulled data, a proposal made there).

Keys and sign-ins never leave Bob: a plugin's commands that call out (`needs: network`) and those that make
changes live run on Bob, through bob_plugin_run and bob_make_live.
"""

from __future__ import annotations

import json
from pathlib import Path

import mcp_types as types

from server.door import store as door

FILE_LIMIT = 2 * 1024 * 1024   # bob_file_put: proposals and small tables, not data pulls

TOOLS = [
    types.Tool(name="bob_accounts", description=(
        "What you can use in Bob here: each plugin, what it is for, its accounts with your permission (read, or "
        "read & write), and its commands: those that run on Bob (they call out, with keys Bob keeps) through "
        "bob_plugin_run, and those that run on this computer once you have the plugin (bob_plugin_get). Call it "
        "first."), inputSchema={"type": "object", "properties": {}}),
    types.Tool(name="bob_plugin_get", description=(
        "The approved version of a plugin, to run its offline commands on this computer: a one-time download "
        "link (ten minutes), how to set it up, and the settings each account's runs need. Its other commands "
        "run on Bob (bob_plugin_run); changes go live only through bob_make_live."),
        inputSchema={"type": "object", "properties": {"plugin": {"type": "string"}}, "required": ["plugin"]}),
    types.Tool(name="bob_file_get", description=(
        "Download a file from Bob: with plugin and account, from that account's data folder (what its runs "
        "pulled); otherwise from this connection's folder on Bob. Leave path empty to list the files. Returns a "
        "one-time link (ten minutes): fetch it with curl into the plugin's local data folder."),
        inputSchema={"type": "object", "properties": {
            "path": {"type": "string"}, "plugin": {"type": "string"}, "account": {"type": "string"}}}),
    types.Tool(name="bob_file_put", description=(
        "Send a small text file (a proposal, a table; up to 2 MB) from this computer to this connection's folder "
        "on Bob, e.g. a proposal to pass to bob_make_live. Returns its path on Bob."),
        inputSchema={"type": "object", "properties": {"name": {"type": "string"}, "content": {"type": "string"}},
                     "required": ["name", "content"]}),
]
NAMES = {tool.name for tool in TOOLS}


class DoorToolError(Exception):
    """A plain message the person's AI can act on."""


def run(found, name: str, arguments: dict, public_url: str) -> dict:
    if name == "bob_accounts":
        return accounts(found)
    if name == "bob_plugin_get":
        return plugin_get(found, str(arguments.get("plugin") or ""), public_url)
    if name == "bob_file_get":
        return file_get(found, arguments, public_url)
    return file_put(found, str(arguments.get("name") or ""), str(arguments.get("content") or ""))


def accounts(found) -> dict:
    manifests = _manifests(found)
    plugins = []
    for package in found.scope.packages:
        manifest = manifests.get(package.name)
        entry = {"plugin": package.name, "label": package.label or package.name, "use_when": package.use_when,
                 "accounts": [{"name": r.name, "permission": r.permission} for r in package.resources]}
        if manifest is not None and manifest.commands:
            entry.update(_where_commands_run(found, package.name, manifest))
        plugins.append(entry)
    return {"plugins": plugins, "note": "Ask about an account by its name. Pass it as --resource NAME to "
            "bob_plugin_run when the plugin has several here."}


def plugin_get(found, plugin: str, public_url: str) -> dict:
    from server import app as bob
    from kernel.catalog.registry import PackageRegistry

    if plugin not in (found.scope.uploaded or {}):
        raise DoorToolError(f"{plugin or 'that plugin'} is not one you can use here: see bob_accounts")
    if plugin in door.bob_only(found_store()):
        raise DoorToolError(f"{plugin} runs only on Bob: use bob_plugin_run for every command")
    registry = PackageRegistry(found_store(), bob.STATE_ROOT / "packages")
    live = registry.live(plugin)
    target = _downloads() / f"{door.new_secret()}.zip"
    target.write_bytes(registry.export(live.id))
    return {"plugin": plugin, "version": live.version, "source": str(live.files.get("source") or ""),
            "download": _link(found.user_id, target, f"{plugin}-v{live.version}.zip", public_url),
            "setup": _setup(plugin), "accounts": _local_settings(found, plugin)}


def file_get(found, arguments: dict, public_url: str) -> dict:
    root = _root(found, str(arguments.get("plugin") or ""), str(arguments.get("account") or ""))
    path = str(arguments.get("path") or "").strip()
    if not path:
        files = [p for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()][:500]
        return {"files": [{"path": p.relative_to(root).as_posix(), "bytes": p.stat().st_size} for p in files]}
    target = _inside(root, path)
    if not target.is_file():
        raise DoorToolError(f"no file {path} there: leave path empty to list them")
    return {"path": path, "bytes": target.stat().st_size,
            "download": _link(found.user_id, target, target.name, public_url)}


def file_put(found, name: str, content: str) -> dict:
    if not name or Path(name).name != name or name.startswith("."):
        raise DoorToolError("name: a plain file name, such as proposal.json")
    if len(content.encode()) > FILE_LIMIT:
        raise DoorToolError("too large: bob_file_put takes up to 2 MB")
    target = found.workspace / "from-your-computer" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return {"path": target.relative_to(found.workspace).as_posix()}


def found_store():
    from server import app as bob
    return bob.app.state.store


def _manifests(found) -> dict:
    from server import app as bob
    from server.package_chat import plugin_manifests
    return plugin_manifests(found_store(), bob.STATE_ROOT)


def _where_commands_run(found, plugin: str, manifest) -> dict:
    """Which commands run on Bob (they call out) and which on this computer (they work on files alone)."""
    uploaded = plugin in (found.scope.uploaded or {}) and plugin not in door.bob_only(found_store())
    on_bob, here = [], []
    for name in manifest.commands:
        about = manifest.command_info.get(name, {}).get("about", "")
        (here if uploaded and not manifest.calls_out(name, []) else on_bob).append({"command": name, "about": about})
    return {"run_on_bob": on_bob, "run_here": here}


def _local_settings(found, plugin: str) -> list[dict]:
    """What each account's runs read, as Bob would set it (never keys or sign-ins)."""
    info = (found.scope.uploaded.get(plugin) or {}).get("resource_info") or {}
    settings = []
    for name, item in info.items():
        variables = {"BOB_RESOURCE_NAME": name, "BOB_RESOURCE_ID": str(item.get("external_id") or ""),
                     "BOB_RESOURCE_KEY": str(item.get("id") or ""),
                     "BOB_SETTINGS": json.dumps(item.get("settings") or {}, sort_keys=True)}
        if item.get("goals"):
            variables["BOB_GOALS"] = json.dumps(item["goals"], sort_keys=True)
        settings.append({"account": name, "environment": variables})
    return settings


def _setup(plugin: str) -> str:
    return (f"curl -sSfL '<download>' -o {plugin}.zip && unzip -oq {plugin}.zip && cd {plugin}, then set up its "
            "libraries with uv: `uv sync --locked` when it has uv.lock, else `uv venv` and `uv pip install` the "
            "libraries its package.yaml lists. Run a command from run_here as package.yaml's `run` line, in the "
            "plugin's folder, with the account's environment below plus BOB_DATA_DIR and BOB_OUTPUT_DIR set to a "
            "local folder holding the files bob_file_get gave you. It needs no network; run the others on Bob.")


def _root(found, plugin: str, account: str) -> Path:
    if not plugin:
        return found.workspace
    resources = ((found.scope.uploaded or {}).get(plugin) or {}).get("resources") or {}
    if not resources:
        raise DoorToolError(f"{plugin} is not one you can use here: see bob_accounts")
    name = account or (next(iter(resources)) if len(resources) == 1 else "")
    if name not in resources:
        raise DoorToolError(f"name the account: one of {', '.join(sorted(resources))}")
    from kernel.runtime.run import ResourcePaths
    return ResourcePaths(Path(resources[name])).data


def _inside(root: Path, path: str) -> Path:
    target = (root / path).resolve()
    if not target.is_relative_to(root.resolve()) or any(part.startswith(".") for part in Path(path).parts):
        raise DoorToolError("that path is outside the folder")
    return target


def _downloads() -> Path:
    from server import app as bob
    folder = bob.STATE_ROOT / "runtime" / "door-downloads"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.zip"):   # plugin zips are made per request and never kept
        if old.stat().st_mtime < door.now() - door.LINK_SECONDS:
            old.unlink(missing_ok=True)
    return folder


def _link(user_id: str, path: Path, filename: str, public_url: str) -> str:
    token = door.new_secret()
    found_store().run("INSERT INTO door_downloads VALUES (?,?,?,?,?,?)",
                      (door.digest(token), user_id, str(path), filename, door.now() + door.LINK_SECONDS, None))
    return f"{public_url}/connect/download/{token}"
