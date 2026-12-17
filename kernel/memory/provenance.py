"""Where a turn's numbers came from, read from the job's own record (not from what the brain says).

Bob's server records every completed command and tool call of a job in `job_events`. A page saved
during the turn draws on:
  - each uploaded plugin run with `./bob run <plugin> ... [--resource NAME]` (the named resource, or
    the plugin's only resource in the conversation);
  - for `./bob <command>` (the plugin in the chat that declares that command) or a tool on Bob's tool server (its
    plugin, or the plugin an ability's tool names), the resource that plugin works on this turn: its focus or only
    resource, which the server names in BOB_TURN_SOURCES ({plugin: resource id}).
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from kernel.memory.wiki import Provenance, Source, wiki_folder

KERNEL_SUBCOMMANDS = {"run", "ledger"}


def job_provenance(environment: dict[str, str] | None = None,
                   tool_plugins: dict[str, str | None] | None = None) -> tuple[Provenance, dict[str, str]]:
    """The provenance of the current job and the client's folder names (folder -> resource name)."""
    env = environment if environment is not None else dict(os.environ)
    db_path, client = env.get("BOB_METADATA_DB", ""), env.get("BOB_CLIENT_INSTANCE_ID", "")
    if not db_path or not client:
        return Provenance(), {}
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        names = {wiki_folder(row["external_id"] or "", row["id"]): row["name"] for row in
                 db.execute("SELECT id,name,external_id FROM resources WHERE client_instance_id=? AND is_active=1", (client,))}
        steps = _steps(db, env.get("BOB_HOST_JOB_ID", ""))
        sources = _sources(db, client, steps, env, tool_plugins or {})
        return Provenance(sources=tuple(sources), method=tuple(_method(steps)), thread=_thread(db, env),
                          saved_by=_user(db, env.get("BOB_SCHEDULE_USER_ID", ""))), names


def run_provenance(environment: dict[str, str], plugin: str, command: str, resource: str, *,
                   counts: bool = True, handed: list[dict] = (), target: str = "") -> tuple[Provenance, dict[str, str]]:
    """A plugin command's result: its resource (unless the plugin has no wiki folder), the resources whose
    handed-over files it worked from (`source.resource` of each), and the resource it was made for."""
    db_path, client = environment.get("BOB_METADATA_DB", ""), environment.get("BOB_CLIENT_INSTANCE_ID", "")
    method = (f"./bob run {plugin} {command}",)
    if not db_path or not client:
        return Provenance(method=method), {}
    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        names = {wiki_folder(row["external_id"] or "", row["id"]): row["name"] for row in
                 db.execute("SELECT id,name,external_id FROM resources WHERE client_instance_id=? AND is_active=1", (client,))}
        found = [_named_source(db, client, plugin, resource)] if counts else []
        for doc_source in handed:
            found.append(_id_source(db, client, str(doc_source.get("plugin", "")), str(doc_source.get("resource", ""))))
        if target:
            found.append(_target_source(db, client, target))
        sources = sorted({source.folder: source for source in found if source}.values(), key=lambda source: source.folder)
        return Provenance(sources=tuple(sources), method=method, thread=_thread(db, environment),
                          saved_by=_user(db, environment.get("BOB_SCHEDULE_USER_ID", ""))), names


def _target_source(db: sqlite3.Connection, client: str, name: str) -> Source | None:
    row = db.execute("SELECT id,name,external_id,package_name FROM resources WHERE client_instance_id=? AND is_active=1 "
                     "AND (lower(name)=lower(?) OR external_id=? OR id=?)", (client, name, name, name)).fetchone()
    return Source(wiki_folder(row["external_id"] or "", row["id"]), row["name"], row["package_name"]) if row else None


def _steps(db: sqlite3.Connection, job_id: str) -> list[dict]:
    steps = []
    for (payload,) in db.execute("SELECT payload FROM job_events WHERE job_id=? AND event_type='agent' ORDER BY event_id", (job_id,)):
        try:
            event = json.loads(payload)
        except (TypeError, ValueError):
            continue
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("exit_code") in (None, 0) and item.get("status") != "failed":
            steps.append(item)
    return steps


def _sources(db: sqlite3.Connection, client: str, steps: list[dict], env: dict[str, str],
             tool_plugins: dict[str, str | None]) -> list[Source]:
    packages = _packages(env)
    uploaded, turn = _uploaded_resources(packages), _turn_sources(env)
    found: dict[str, Source] = {}
    for item in steps:
        for source in _step_sources(db, client, item, packages, uploaded, turn, tool_plugins):
            found[source.folder] = source
    return sorted(found.values(), key=lambda source: source.folder)


def _step_sources(db, client: str, item: dict, packages: dict[str, dict], uploaded: dict[str, list[str]],
                  turn: dict[str, str], tool_plugins: dict[str, str | None]) -> list[Source]:
    if item.get("tool") == "bob" and item.get("subcommand") == "run" and item.get("action"):
        return _run_sources(db, client, item, uploaded)
    if item.get("tool") == "bob" and item.get("subcommand") not in KERNEL_SUBCOMMANDS:
        plugins = _declaring(packages, str(item.get("subcommand") or ""))   # ./bob <command>
    else:
        plugins = _tool_plugins(item, tool_plugins)
        if item.get("resource"):   # the account the call named, not the turn's default
            return [source for plugin in plugins if (source := _named_source(db, client, plugin, item["resource"]))]
    sources = [_id_source(db, client, plugin, turn[plugin]) for plugin in plugins if plugin in turn]
    return [source for source in sources if source]


def _tool_plugins(item: dict, tool_plugins: dict[str, str | None]) -> list[str]:
    """The plugin a tool call worked on: the tool's own, or for an ability's tool (e.g. analysis) the one it names."""
    if item.get("type") not in {"mcp_tool_call", "mcp_call"}:
        return []
    owner = str(tool_plugins.get(item.get("tool")) or "")
    if owner.startswith("ability:"):
        owner = str(item.get("plugin") or "")
    return [owner] if owner else []


def _run_sources(db, client: str, item: dict, uploaded: dict[str, list[str]]) -> list[Source]:
    """`./bob run <plugin> ...`: the named resource, or the plugin's only one in the conversation."""
    names = uploaded.get(item["action"], [])
    name = item.get("resource") or (names[0] if len(names) == 1 else "")
    source = _named_source(db, client, item["action"], name) if name else None
    return [source] if source else []


def _declaring(packages: dict[str, dict], command: str) -> list[str]:
    """The plugin in this chat that declares `command`, as `./bob <command>` finds it (kernel.runtime.cli)."""
    from kernel.runtime.cli import declared_commands
    owners = [name for name, entry in packages.items()
              if command and isinstance(entry, dict) and (entry.get("manifest") or entry.get("home"))
              and command in declared_commands(entry)]
    return owners if len(owners) == 1 else []


def _turn_sources(env: dict[str, str]) -> dict[str, str]:
    try:
        value = json.loads(env.get("BOB_TURN_SOURCES") or "{}")
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in value.items() if v} if isinstance(value, dict) else {}


def _packages(env: dict[str, str]) -> dict[str, dict]:
    try:
        packages = json.loads(Path(env.get("BOB_PACKAGES_FILE", "")).read_text())
    except (OSError, ValueError):
        return {}
    return packages if isinstance(packages, dict) else {}


def _uploaded_resources(packages: dict[str, dict]) -> dict[str, list[str]]:
    return {name: list((entry or {}).get("resources") or {}) for name, entry in packages.items()}


def _named_source(db: sqlite3.Connection, client: str, plugin: str, name: str) -> Source | None:
    row = db.execute("SELECT id,name,external_id FROM resources WHERE client_instance_id=? AND package_name=? AND "
                     "(name=? OR replace(external_id,'-','')=?)",   # by name or its own id, as pick_resource takes it
                     (client, plugin, name, str(name).replace("-", ""))).fetchone()
    if not row:
        return None
    version = db.execute("SELECT version FROM packages WHERE name=? AND status='live' ORDER BY version DESC LIMIT 1",
                         (plugin,)).fetchone()
    return Source(wiki_folder(row["external_id"] or "", row["id"]), row["name"], plugin, str(version[0]) if version else "")


def _id_source(db: sqlite3.Connection, client: str, plugin: str, resource_id: str) -> Source | None:
    row = db.execute("SELECT id,name,external_id FROM resources WHERE client_instance_id=? AND package_name=? AND id=?",
                     (client, plugin, resource_id)).fetchone()
    return Source(wiki_folder(row["external_id"] or "", row["id"]), row["name"], plugin) if row else None


def _method(steps: list[dict]) -> list[str]:
    seen: list[str] = []
    for item in steps:
        if item.get("tool") == "bob" and item.get("subcommand"):
            step = " ".join(filter(None, ("./bob", item["subcommand"], item.get("action"), item.get("command_name"))))
        elif item.get("type") in {"mcp_tool_call", "mcp_call"} and item.get("tool") and item["tool"] not in {"bob_memory_save", "bob_search"}:
            step = item["tool"]
        else:
            continue
        if step not in seen:
            seen.append(step)
    return seen


def _thread(db: sqlite3.Connection, env: dict[str, str]) -> str:
    cid = env.get("BOB_SCHEDULE_CONVERSATION_ID", "")
    row = db.execute("SELECT title FROM conversations WHERE id=?", (cid,)).fetchone() if cid else None
    return f"{row[0]} ({cid})" if row else cid


def _user(db: sqlite3.Connection, user_id: str) -> str:
    row = db.execute("SELECT email_or_identifier FROM users WHERE id=?", (user_id,)).fetchone() if user_id else None
    return row[0] if row else ""
