"""The door's own tools, beside Bob's tools (which pass through unchanged, server.door.server):

- bob_accounts: what this person can use here: plugins, their accounts and commands;
- bob_file_get / bob_file_put: a file between Bob and their computer, when they want the file itself;
- bob_report_problem: a result that looks wrong, filed for the plugin's Admin.

Every plugin command runs on Bob (bob_plugin_run, bob_make_live), with the keys and sign-ins Bob keeps. A
plugin's code never leaves Bob: to the person's AI a plugin is its tools, never code to read or work around.
"""

from __future__ import annotations

from pathlib import Path

import mcp_types as types

from server.door import store as door

FILE_LIMIT = 2 * 1024 * 1024   # bob_file_put: proposals and small tables, not data pulls

TOOLS = [
    types.Tool(name="bob_accounts", description=(
        "What you can use in Bob here: each plugin, what it is for, its accounts with your permission (read, or "
        "read & write), and its commands, which run on Bob through bob_plugin_run. Call it first."),
        inputSchema={"type": "object", "properties": {}}),
    types.Tool(name="bob_file_get", description=(
        "Download a file Bob made, when the person asks for the file itself (to open or share it) or needs to "
        "combine it with files of their own: with plugin and account, from that account's data folder; otherwise "
        "from this connection's folder on Bob. Leave path empty to list the files. Returns a one-time link (ten "
        "minutes). For numbers the team will rely on, use Bob's tools rather than your own analysis."),
        inputSchema={"type": "object", "properties": {
            "path": {"type": "string"}, "plugin": {"type": "string"}, "account": {"type": "string"}}}),
    types.Tool(name="bob_file_put", description=(
        "Send a small text file from this computer (a table of the person's own, up to 2 MB) to this connection's "
        "folder on Bob, so Bob's tools can use it. Returns its path on Bob."),
        inputSchema={"type": "object", "properties": {"name": {"type": "string"}, "content": {"type": "string"}},
                     "required": ["name", "content"]}),
    types.Tool(name="bob_report_problem", description=(
        "Report a result from a plugin that looks wrong (missing data, numbers that cannot be right, an error that "
        "should not happen). It reaches the plugin's Admin in Bob. Use it instead of working around the plugin: "
        "never read, patch or redo a plugin's logic yourself. Then tell the person you reported it."),
        inputSchema={"type": "object", "properties": {
            "plugin": {"type": "string"}, "command": {"type": "string", "description": "what you ran"},
            "what_looked_wrong": {"type": "string"}, "expected": {"type": "string"}},
            "required": ["plugin", "what_looked_wrong"]}),
]
NAMES = {tool.name for tool in TOOLS}


class DoorToolError(Exception):
    """A plain message the person's AI can act on."""


def run(found, name: str, arguments: dict, public_url: str) -> dict:
    if name == "bob_accounts":
        return accounts(found)
    if name == "bob_file_get":
        return file_get(found, arguments, public_url)
    if name == "bob_report_problem":
        return report_problem(found, arguments)
    return file_put(found, str(arguments.get("name") or ""), str(arguments.get("content") or ""))


def offered(found) -> set[str]:
    """The plugins this person may use through the door: theirs here, less Bob's built-in features and those the
    Admin keeps in Bob. Read on every call, so an Admin's change counts at once."""
    from server.door.connections import builtin_names
    return {package.name for package in found.scope.packages} - builtin_names() - door.not_offered(found_store())


def accounts(found) -> dict:
    manifests, shown = _manifests(found), offered(found)
    plugins = []
    for package in found.scope.packages:
        if package.name not in shown:
            continue
        manifest = manifests.get(package.name)
        entry = {"plugin": package.name, "label": package.label or package.name, "use_when": package.use_when,
                 "accounts": [{"name": r.name, "permission": r.permission} for r in package.resources]}
        if manifest is not None and manifest.commands:
            entry["commands"] = [{"command": name, "about": manifest.command_info.get(name, {}).get("about", "")}
                                 for name in manifest.commands]
        plugins.append(entry)
    return {"plugins": plugins, "note": "Ask about an account by its name. Pass it as --resource NAME to "
            "bob_plugin_run when the plugin has several here."}


def report_problem(found, arguments: dict) -> dict:
    plugin, what = str(arguments.get("plugin") or "").strip(), str(arguments.get("what_looked_wrong") or "").strip()
    if plugin not in offered(found):
        raise DoorToolError(f"{plugin or 'that plugin'} is not one you can use here: see bob_accounts")
    if not what:
        raise DoorToolError("say what looked wrong")
    found_store().run("INSERT INTO door_reports VALUES (?,?,?,?,?,?,?,?,?)",
                      (door.new_secret()[:16], found.user_id, found.client_instance_id, found.conversation["id"],
                       plugin, str(arguments.get("command") or "")[:500], what[:4000],
                       str(arguments.get("expected") or "")[:2000], door.now()))
    return {"reported": True, "note": f"Reported to the Admin of {plugin} in Bob. Tell the person so."}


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


def _root(found, plugin: str, account: str) -> Path:
    if not plugin:
        return found.workspace
    resources = ((found.scope.uploaded or {}).get(plugin) or {}).get("resources") or {}
    if not resources or plugin not in offered(found):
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


def _link(user_id: str, path: Path, filename: str, public_url: str) -> str:
    token = door.new_secret()
    found_store().run("INSERT INTO door_downloads VALUES (?,?,?,?,?,?)",
                      (door.digest(token), user_id, str(path), filename, door.now() + door.LINK_SECONDS, None))
    return f"{public_url}/connect/download/{token}"
