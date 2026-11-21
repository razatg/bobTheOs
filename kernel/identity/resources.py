"""Resources a package exposes (e.g. "Funnel – India") and per-user grants on them.

Google Ads accounts still live in `client_accounts`; they appear here as resources of the built-in package.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from kernel.runtime.run import ResourcePaths

SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
  id TEXT PRIMARY KEY, client_instance_id TEXT NOT NULL, package_name TEXT NOT NULL, name TEXT NOT NULL,
  is_active INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL, created_at TEXT NOT NULL,
  UNIQUE(client_instance_id, name),
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS resource_grants (
  user_id TEXT NOT NULL, resource_id TEXT NOT NULL, permission TEXT NOT NULL DEFAULT 'read',
  granted_by TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(user_id, resource_id),
  FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(resource_id) REFERENCES resources(id)
);
"""
PERMISSIONS = ("read", "read_write")
RESOURCE_PREFIX = "resource:"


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

    @property
    def picker_id(self) -> str:
        return RESOURCE_PREFIX + self.id


def create_resource(store: Store, client_instance_id: str, package_name: str, name: str, created_by: str) -> Resource:
    clean = " ".join(name.split())
    if not clean:
        raise ValueError("a resource needs a name")
    if store.one("SELECT id FROM resources WHERE client_instance_id=? AND name=?", (client_instance_id, clean)):
        raise ValueError(f"a resource called '{clean}' already exists")
    resource_id = uuid.uuid4().hex
    store.run("INSERT INTO resources (id,client_instance_id,package_name,name,is_active,created_by,created_at) "
              "VALUES (?,?,?,?,1,?,?)", (resource_id, client_instance_id, package_name, clean, created_by, _now()))
    return get_resource(store, client_instance_id, resource_id)


def get_resource(store: Store, client_instance_id: str, resource_id: str) -> Resource:
    row = store.one("SELECT * FROM resources WHERE id=? AND client_instance_id=?", (resource_id, client_instance_id))
    if not row:
        raise AccessError("resource not found")
    return _resource(row)


def list_resources(store: Store, client_instance_id: str) -> list[Resource]:
    rows = store.all("SELECT * FROM resources WHERE client_instance_id=? ORDER BY name", (client_instance_id,))
    return [_resource(row) for row in rows]


def grant(store: Store, resource: Resource, user_id: str, permission: str, granted_by: str) -> None:
    if permission not in PERMISSIONS:
        raise ValueError("permission must be read or read_write")
    member = store.one("SELECT 1 FROM client_memberships WHERE user_id=? AND client_instance_id=? AND status='approved'",
                       (user_id, resource.client_instance_id))
    if not member:
        raise AccessError("the user is not a member of this client")
    store.run("""INSERT INTO resource_grants (user_id,resource_id,permission,granted_by,created_at) VALUES (?,?,?,?,?)
                 ON CONFLICT(user_id,resource_id) DO UPDATE SET permission=excluded.permission,
                 granted_by=excluded.granted_by""", (user_id, resource.id, permission, granted_by, _now()))


def revoke(store: Store, resource: Resource, user_id: str) -> None:
    store.run("DELETE FROM resource_grants WHERE user_id=? AND resource_id=?", (user_id, resource.id))


def grants_for(store: Store, resource: Resource) -> dict[str, str]:
    rows = store.all("SELECT user_id, permission FROM resource_grants WHERE resource_id=?", (resource.id,))
    return {row["user_id"]: row["permission"] for row in rows}


def permitted_resources(store: Store, user_id: str, role: str, client_instance_id: str) -> list[Resource]:
    """Active resources the user may open. Admins see every resource of the client."""
    if role == "admin":
        rows = store.all("SELECT * FROM resources WHERE client_instance_id=? AND is_active=1 ORDER BY name",
                         (client_instance_id,))
    else:
        rows = store.all("""SELECT r.* FROM resources r JOIN resource_grants g ON g.resource_id=r.id
                            WHERE r.client_instance_id=? AND r.is_active=1 AND g.user_id=? ORDER BY r.name""",
                         (client_instance_id, user_id))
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


def parse_picker_id(value: str) -> str | None:
    """Resource id from a picker value such as 'resource:<id>', or None for a Google Ads account id."""
    return value[len(RESOURCE_PREFIX):] if value.startswith(RESOURCE_PREFIX) else None


def resource_paths(state_root: Path, resource: Resource) -> ResourcePaths:
    return ResourcePaths(state_root / "resources" / resource.client_instance_id / resource.id)


def _resource(row) -> Resource:
    return Resource(id=row["id"], client_instance_id=row["client_instance_id"], package_name=row["package_name"],
                    name=row["name"], is_active=bool(row["is_active"]))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
