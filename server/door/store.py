"""The door's tables: the apps people connected (Claude, Codex), the sign-ins in flight, the tokens Bob issued,
the approvals asked for from outside Bob, the problems reported, which clients the door is open to and which plugins it offers.

Tokens and codes are stored only as SHA-256 hashes: a copy of the database gives no one a way in.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS door_apps (
  client_id TEXT PRIMARY KEY, info_json TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS door_requests (
  id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params_json TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS door_codes (
  code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL,
  params_json TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS door_tokens (
  token_hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL, user_id TEXT NOT NULL,
  client_instance_id TEXT NOT NULL, scopes TEXT NOT NULL, resource TEXT, expires_at REAL NOT NULL,
  created_at REAL NOT NULL, revoked_at REAL
);
CREATE INDEX IF NOT EXISTS idx_door_tokens_user ON door_tokens(user_id, client_instance_id);
CREATE TABLE IF NOT EXISTS door_clients (
  client_instance_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, changed_by TEXT, changed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS door_not_offered (
  plugin TEXT PRIMARY KEY, changed_by TEXT, changed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS door_reports (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  plugin TEXT NOT NULL, command TEXT NOT NULL, what TEXT NOT NULL, expected TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS door_approvals (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, plugin TEXT NOT NULL,
  command TEXT NOT NULL, plan TEXT NOT NULL, approval_hash TEXT NOT NULL, summary TEXT NOT NULL,
  status TEXT NOT NULL, created_at REAL NOT NULL, decided_at REAL
);
CREATE TABLE IF NOT EXISTS door_connections (
  user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, client_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
  PRIMARY KEY (user_id, client_instance_id, client_id)
);
CREATE TABLE IF NOT EXISTS door_downloads (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, path TEXT NOT NULL, filename TEXT NOT NULL,
  expires_at REAL NOT NULL, used_at REAL
);
"""

CODE_SECONDS = 300            # a sign-in's code is exchanged at once
ACCESS_SECONDS = 3600         # an access token lasts an hour and renews itself
REFRESH_SECONDS = 30 * 86400  # a connection lasts 30 days of no use
LINK_SECONDS = 600            # a download link works once, within ten minutes


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def now() -> float:
    return time.time()


def door_open(store, client_instance_id: str) -> bool:
    """The Admin switched the door on for this client (it is off until they do)."""
    row = store.one("SELECT enabled FROM door_clients WHERE client_instance_id=?", (client_instance_id,))
    return bool(row and row["enabled"])


def set_door_open(store, client_instance_id: str, enabled: bool, admin: str) -> None:
    store.run("INSERT INTO door_clients VALUES (?,?,?,?) ON CONFLICT(client_instance_id) DO UPDATE SET "
              "enabled=excluded.enabled, changed_by=excluded.changed_by, changed_at=excluded.changed_at",
              (client_instance_id, int(enabled), admin, now()))
    if not enabled:
        store.run("UPDATE door_tokens SET revoked_at=? WHERE client_instance_id=? AND revoked_at IS NULL",
                  (now(), client_instance_id))


def not_offered(store) -> set[str]:
    """Plugins the Admin keeps out of bob-growth-os (their output makes sense only in Bob, e.g. images)."""
    return {row["plugin"] for row in store.all("SELECT plugin FROM door_not_offered")}


def set_offered(store, plugin: str, offered: bool, admin: str) -> None:
    if offered:
        store.run("DELETE FROM door_not_offered WHERE plugin=?", (plugin,))
    else:
        store.run("INSERT OR REPLACE INTO door_not_offered VALUES (?,?,?)", (plugin, admin, now()))


def reports(store, plugin: str) -> list[dict]:
    """Problems people's AIs reported about a plugin, newest first, with who and which client."""
    rows = store.all("SELECT r.*, u.email_or_identifier AS person, c.display_name AS client FROM door_reports r "
                     "JOIN users u ON u.id=r.user_id JOIN client_instances c ON c.id=r.client_instance_id "
                     "WHERE r.plugin=? ORDER BY r.created_at DESC LIMIT 200", (plugin,))
    return [{key: row[key] for key in ("person", "client", "command", "what", "expected", "created_at")}
            for row in rows]


def revoke_person(store, user_id: str, client_instance_id: str) -> int:
    """Disconnect every app this person connected to this client."""
    return store.run("UPDATE door_tokens SET revoked_at=? WHERE user_id=? AND client_instance_id=? AND revoked_at "
                     "IS NULL", (now(), user_id, client_instance_id)).rowcount


def connected_apps(store, user_id: str, client_instance_id: str) -> list[dict]:
    rows = store.all("SELECT DISTINCT t.client_id, a.info_json FROM door_tokens t JOIN door_apps a ON "
                     "a.client_id=t.client_id WHERE t.user_id=? AND t.client_instance_id=? AND t.kind='refresh' AND "
                     "t.revoked_at IS NULL AND t.expires_at>?", (user_id, client_instance_id, now()))
    return [{"id": row["client_id"], "name": json.loads(row["info_json"]).get("client_name") or "An app"}
            for row in rows]
