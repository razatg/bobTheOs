"""Resources a package exposes (an ad account, a funnel dataset) and per-user grants on them.

Every package's resources live here, including Google Ads accounts. A package keeps its own
identifier for the resource in `external_id` (e.g. a customer ID) and its own fields in `settings`.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from kernel.runtime.run import ResourcePaths

SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
  id TEXT PRIMARY KEY, client_instance_id TEXT NOT NULL, package_name TEXT NOT NULL, name TEXT NOT NULL,
  external_id TEXT NOT NULL DEFAULT '', settings_json TEXT NOT NULL DEFAULT '{}', goals_json TEXT NOT NULL DEFAULT '{}',
  is_active INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(client_instance_id, name),
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_external
  ON resources(client_instance_id, package_name, external_id) WHERE external_id <> '';
CREATE TABLE IF NOT EXISTS client_packages (
  client_instance_id TEXT NOT NULL, package_name TEXT NOT NULL, enabled_by TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(client_instance_id, package_name),
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS resource_grants (
  user_id TEXT NOT NULL, resource_id TEXT NOT NULL, permission TEXT NOT NULL DEFAULT 'read',
  granted_by TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(user_id, resource_id),
  FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(resource_id) REFERENCES resources(id)
);
CREATE TABLE IF NOT EXISTS plugin_users (
  client_instance_id TEXT NOT NULL, package_name TEXT NOT NULL, user_id TEXT NOT NULL,
  granted_by TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(client_instance_id, package_name, user_id)
);
-- The name people see for a plugin (the Admin's RENAME); its id stays the package name everywhere else.
CREATE TABLE IF NOT EXISTS plugin_labels (
  package_name TEXT PRIMARY KEY, label TEXT NOT NULL, set_by TEXT NOT NULL, created_at TEXT NOT NULL
);
"""
PERMISSIONS = ("read", "read_write")


class Store(Protocol):
    def one(self, sql: str, args: tuple = ()) -> object: ...
    def all(self, sql: str, args: tuple = ()) -> list: ...
    def run(self, sql: str, args: tuple = ()) -> object: ...


class AccessError(PermissionError):
    """The user may not use this resource."""


@dataclass(frozen=True)
class Resource:
    id: str
    client_instance_id: str
    package_name: str
    name: str
    is_active: bool
    external_id: str = ""
    settings: dict[str, object] = field(default_factory=dict)
    goals: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Grant:
    user_id: str
    resource_id: str
    permission: str


def enable_package(store: Store, client_instance_id: str, package_name: str, enabled_by: str) -> None:
    """Switch a package on for a client; its resources then show in that client's chat picker."""
    store.run("INSERT OR IGNORE INTO client_packages (client_instance_id,package_name,enabled_by,created_at) "
              "VALUES (?,?,?,?)", (client_instance_id, package_name, enabled_by, _now()))


def disable_package(store: Store, client_instance_id: str, package_name: str) -> None:
    """Switch a package off for a client. Its resources and data are kept but hidden from chat."""
    store.run("DELETE FROM client_packages WHERE client_instance_id=? AND package_name=?", (client_instance_id, package_name))


def plugin_users(store: Store, client_instance_id: str, package_name: str) -> set[str]:
    """Who may use a plugin without resources that is given to chosen people (package.yaml `access: chosen`)."""
    rows = store.all("SELECT user_id FROM plugin_users WHERE client_instance_id=? AND package_name=?",
                     (client_instance_id, package_name))
    return {row["user_id"] for row in rows}


def set_plugin_user(store: Store, client_instance_id: str, package_name: str, user_id: str, allowed: bool,
                    granted_by: str) -> None:
    if allowed:
        store.run("INSERT OR IGNORE INTO plugin_users (client_instance_id,package_name,user_id,granted_by,created_at) "
                  "VALUES (?,?,?,?,?)", (client_instance_id, package_name, user_id, granted_by, _now()))
    else:
        store.run("DELETE FROM plugin_users WHERE client_instance_id=? AND package_name=? AND user_id=?",
                  (client_instance_id, package_name, user_id))


def plugin_labels(store: Store) -> dict[str, str]:
    """Plugin id -> the name people see, for the plugins the Admin renamed."""
    return {row["package_name"]: row["label"] for row in store.all("SELECT package_name, label FROM plugin_labels")}


def set_plugin_label(store: Store, package_name: str, label: str, set_by: str) -> None:
    """Show a plugin under another name; an empty name goes back to its id."""
    if label:
        store.run("INSERT INTO plugin_labels (package_name,label,set_by,created_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(package_name) DO UPDATE SET label=excluded.label, set_by=excluded.set_by",
                  (package_name, label, set_by, _now()))
    else:
        store.run("DELETE FROM plugin_labels WHERE package_name=?", (package_name,))


def plugin_footprint(store: Store, package_name: str) -> dict[str, list]:
    """Everything set up for a plugin across clients: where it is switched on, its resources, who was ticked."""
    rows = store.all("SELECT * FROM resources WHERE package_name=?", (package_name,))
    return {
        "clients": [row[0] for row in store.all("SELECT client_instance_id FROM client_packages WHERE package_name=?",
                                                (package_name,))],
        "resources": [_resource(row) for row in rows],
        "users": [tuple(row) for row in store.all("SELECT client_instance_id, user_id FROM plugin_users "
                                                  "WHERE package_name=?", (package_name,))],
    }


def forget_plugin(store: Store, package_name: str) -> list[Resource]:
    """Remove a deleted plugin from every client: switches, resources and their grants, ticked users.
    Returns the resources removed, whose folders the caller deletes."""
    removed = plugin_footprint(store, package_name)["resources"]
    for resource in removed:
        store.run("DELETE FROM resource_grants WHERE resource_id=?", (resource.id,))
    for table in ("resources", "client_packages", "plugin_users", "plugin_labels"):
        store.run(f"DELETE FROM {table} WHERE package_name=?", (package_name,))
    return removed


def enabled_packages(store: Store, client_instance_id: str) -> set[str]:
    rows = store.all("SELECT package_name FROM client_packages WHERE client_instance_id=?", (client_instance_id,))
    return {row["package_name"] for row in rows}


def create_resource(store: Store, client_instance_id: str, package_name: str, name: str, created_by: str, *,
                    external_id: str = "", settings: Mapping[str, object] | None = None) -> Resource:
    clean = _clean_name(name)
    _check_unique(store, client_instance_id, package_name, clean, external_id, exclude_id="")
    resource_id = uuid.uuid4().hex
    store.run("""INSERT INTO resources (id,client_instance_id,package_name,name,external_id,settings_json,goals_json,
                 is_active,created_by,created_at) VALUES (?,?,?,?,?,?,'{}',1,?,?)""",
              (resource_id, client_instance_id, package_name, clean, external_id, json.dumps(dict(settings or {})),
               created_by, _now()))
    return get_resource(store, client_instance_id, resource_id)


def update_resource(store: Store, resource: Resource, *, name: str | None = None, external_id: str | None = None,
                    is_active: bool | None = None, settings: Mapping[str, object] | None = None,
                    goals: Mapping[str, object] | None = None) -> Resource:
    clean = _clean_name(name) if name is not None else resource.name
    external = resource.external_id if external_id is None else external_id
    _check_unique(store, resource.client_instance_id, resource.package_name, clean, external, exclude_id=resource.id)
    store.run("""UPDATE resources SET name=?,external_id=?,is_active=?,settings_json=?,goals_json=? WHERE id=?""",
              (clean, external, int(resource.is_active if is_active is None else is_active),
               json.dumps(dict(resource.settings if settings is None else settings)),
               json.dumps(dict(resource.goals if goals is None else goals)), resource.id))
    return get_resource(store, resource.client_instance_id, resource.id)


def change_external_id(store: Store, state_root: Path, resource: Resource, external_id: str) -> Resource:
    """Correct a resource's own id (e.g. a mistyped ad account id). Its wiki folder and its decisions are named
    after that id, so both move with it; a run's data folder is named after Bob's id and stays put."""
    from kernel.memory.wiki import client_wiki, wiki_folder

    old, new = wiki_folder(resource.external_id, resource.id), wiki_folder(external_id, resource.id)
    moves = [(base / old, base / new) for base in (client_wiki(state_root, resource.client_instance_id),
                                                   state_root / "decisions")] if old != new else []
    for source, target in moves:
        if source.exists() and target.exists():
            raise ValueError(f"both {old} and {new} already have saved history in {target.parent.name}; "
                             "nothing was changed")
    updated = update_resource(store, resource, external_id=external_id)
    for source, target in moves:
        if source.exists():
            source.rename(target)
    return updated


def delete_resource(store: Store, resource: Resource) -> None:
    """Remove a resource from the client: its settings, goals and who may open it. Its chats lose it, as when it
    is switched off. Its wiki folder, decisions and data are kept, so adding it again with the same id finds
    its history."""
    store.run("DELETE FROM resource_grants WHERE resource_id=?", (resource.id,))
    store.run("DELETE FROM resources WHERE id=? AND client_instance_id=?", (resource.id, resource.client_instance_id))


def get_resource(store: Store, client_instance_id: str, resource_id: str) -> Resource:
    row = store.one("SELECT * FROM resources WHERE id=? AND client_instance_id=?", (resource_id, client_instance_id))
    if not row:
        raise AccessError("resource not found")
    return _resource(row)


def list_resources(store: Store, client_instance_id: str, package_name: str | None = None) -> list[Resource]:
    if package_name:
        rows = store.all("SELECT * FROM resources WHERE client_instance_id=? AND package_name=? ORDER BY name",
                         (client_instance_id, package_name))
    else:
        rows = store.all("SELECT * FROM resources WHERE client_instance_id=? ORDER BY package_name, name",
                         (client_instance_id,))
    return [_resource(row) for row in rows]


def grant(store: Store, resource: Resource, user_id: str, permission: str, granted_by: str) -> None:
    """Set a user's access."""
    if permission not in PERMISSIONS:
        raise ValueError("permission must be read or read_write")
    member = store.one("SELECT 1 FROM client_memberships WHERE user_id=? AND client_instance_id=? AND status='approved'",
                       (user_id, resource.client_instance_id))
    if not member:
        raise AccessError("the user is not a member of this client")
    store.run("""INSERT INTO resource_grants (user_id,resource_id,permission,granted_by,created_at)
                 VALUES (?,?,?,?,?) ON CONFLICT(user_id,resource_id) DO UPDATE SET permission=excluded.permission,
                 granted_by=excluded.granted_by""",
              (user_id, resource.id, permission, granted_by, _now()))


def revoke(store: Store, resource: Resource, user_id: str) -> None:
    store.run("DELETE FROM resource_grants WHERE user_id=? AND resource_id=?", (user_id, resource.id))


def revoke_all(store: Store, client_instance_id: str, user_id: str) -> None:
    store.run("DELETE FROM resource_grants WHERE user_id=? AND resource_id IN "
              "(SELECT id FROM resources WHERE client_instance_id=?)", (user_id, client_instance_id))


def grants_for(store: Store, resource: Resource) -> dict[str, str]:
    rows = store.all("SELECT user_id, permission FROM resource_grants WHERE resource_id=?", (resource.id,))
    return {row["user_id"]: row["permission"] for row in rows}


def client_grants(store: Store, client_instance_id: str) -> list[Grant]:
    rows = store.all("""SELECT g.* FROM resource_grants g JOIN resources r ON r.id=g.resource_id
                        WHERE r.client_instance_id=?""", (client_instance_id,))
    return [Grant(row["user_id"], row["resource_id"], row["permission"]) for row in rows]


def permitted_resources(store: Store, user_id: str, role: str, client_instance_id: str, *,
                        package_name: str | None = None, active_only: bool = True) -> list[Resource]:
    """Resources the user may open, from packages switched on for the client. Admins see all of those."""
    filters = ["r.client_instance_id=?", "EXISTS (SELECT 1 FROM client_packages cp WHERE cp.client_instance_id="
               "r.client_instance_id AND cp.package_name=r.package_name)"]
    args = [client_instance_id]
    if active_only:
        filters.append("r.is_active=1")
    if package_name:
        filters.append("r.package_name=?")
        args.append(package_name)
    if role != "admin":
        filters.append("EXISTS (SELECT 1 FROM resource_grants g WHERE g.resource_id=r.id AND g.user_id=?)")
        args.append(user_id)
    rows = store.all(f"SELECT r.* FROM resources r WHERE {' AND '.join(filters)} ORDER BY r.name", tuple(args))
    return [_resource(row) for row in rows]


def resource_permission(store: Store, user_id: str, role: str, resource: Resource) -> str:
    """'read' or 'read_write'; raises when the user has no access or the resource is inactive."""
    if not resource.is_active:
        raise AccessError("this resource is not active")
    if role == "admin":
        return "read_write"
    row = store.one("SELECT permission FROM resource_grants WHERE user_id=? AND resource_id=?", (user_id, resource.id))
    if not row or row["permission"] not in PERMISSIONS:
        raise AccessError("you do not have access to this resource")
    return row["permission"]


SCHEDULER = "scheduler"   # the built-in plugin that runs a user's prompts on a schedule (packages/scheduler)


def may_schedule(store: Store, user_id: str, role: str, client_instance_id: str) -> bool:
    """Scheduler is switched on for the client, and the user is an Admin or ticked for it on Users & Access."""
    if not store.one("SELECT 1 FROM client_packages WHERE client_instance_id=? AND package_name=?",
                     (client_instance_id, SCHEDULER)):
        return False
    return role == "admin" or user_id in plugin_users(store, client_instance_id, SCHEDULER)


def current_permission(db_path: str | Path, user_id: str, client_instance_id: str, package_name: str,
                       external_id: str) -> str:
    """The user's permission on a resource right now, read from the metadata database.

    Write commands call this at the moment of applying, so a grant changed or revoked after the
    conversation started still counts. Raises AccessError when the user may not use the resource."""
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        store = _ReadOnly(db)
        user = store.one("SELECT role FROM users WHERE id=?", (user_id,))
        row = store.one("""SELECT r.* FROM resources r JOIN client_packages cp ON cp.client_instance_id=r.client_instance_id
                           AND cp.package_name=r.package_name WHERE r.client_instance_id=? AND r.package_name=?
                           AND REPLACE(r.external_id,'-','')=?""",
                        (client_instance_id, package_name, external_id.replace("-", "")))
        if not user or not row:
            raise AccessError("you do not have access to this resource")
        return resource_permission(store, user_id, user["role"], _resource(row))


class _ReadOnly:
    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def one(self, sql: str, args: tuple = ()) -> object:
        return self.db.execute(sql, args).fetchone()

    def all(self, sql: str, args: tuple = ()) -> list:
        return self.db.execute(sql, args).fetchall()

    def run(self, sql: str, args: tuple = ()) -> object:
        raise AccessError("read-only")


def resource_paths(state_root: Path, resource: Resource) -> ResourcePaths:
    return ResourcePaths(state_root / "resources" / resource.client_instance_id / resource.id)


def _clean_name(name: str) -> str:
    clean = " ".join(name.split())
    if not clean:
        raise ValueError("a resource needs a name")
    return clean


def _check_unique(store: Store, client_instance_id: str, package_name: str, name: str, external_id: str,
                  exclude_id: str) -> None:
    if store.one("SELECT id FROM resources WHERE client_instance_id=? AND name=? AND id<>?",
                 (client_instance_id, name, exclude_id)):
        raise ValueError(f"a resource called '{name}' already exists")
    if external_id and store.one("SELECT id FROM resources WHERE client_instance_id=? AND package_name=? "
                                 "AND external_id=? AND id<>?", (client_instance_id, package_name, external_id, exclude_id)):
        raise ValueError(f"{package_name} already has a resource with id {external_id}")


def _resource(row) -> Resource:
    return Resource(id=row["id"], client_instance_id=row["client_instance_id"], package_name=row["package_name"],
                    name=row["name"], is_active=bool(row["is_active"]), external_id=row["external_id"],
                    settings=json.loads(row["settings_json"] or "{}"), goals=json.loads(row["goals_json"] or "{}"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
