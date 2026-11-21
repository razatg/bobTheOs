"""Settings a package needs, stored by the kernel so package code never handles raw storage.

- package settings: once per environment (e.g. an OAuth app and developer token)
- connections: once per client and package (e.g. a manager account)
- platform settings: Bob-wide values (e.g. the public base URL)

Secrets are stored elsewhere; these tables hold only references to them.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

SCHEMA = """
CREATE TABLE IF NOT EXISTS package_settings (
  package_name TEXT NOT NULL, environment TEXT NOT NULL, settings_json TEXT NOT NULL DEFAULT '{}',
  secrets_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL, PRIMARY KEY(package_name, environment)
);
CREATE TABLE IF NOT EXISTS connections (
  client_instance_id TEXT NOT NULL, package_name TEXT NOT NULL, settings_json TEXT NOT NULL DEFAULT '{}',
  secrets_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL, PRIMARY KEY(client_instance_id, package_name),
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS platform_settings (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""


class Store(Protocol):
    def one(self, sql: str, args: tuple = ()) -> object: ...
    def run(self, sql: str, args: tuple = ()) -> object: ...


@dataclass(frozen=True)
class Settings:
    settings: dict[str, object] = field(default_factory=dict)
    secrets: dict[str, str] = field(default_factory=dict)  # name -> secret reference

    @property
    def configured(self) -> bool:
        return bool(self.settings or self.secrets)


def environment_name() -> str:
    return os.getenv("BOB_ENVIRONMENT", "local").strip().lower() or "local"


def package_settings(store: Store, package_name: str) -> Settings:
    row = store.one("SELECT * FROM package_settings WHERE package_name=? AND environment=?",
                    (package_name, environment_name()))
    return _settings(row)


def save_package_settings(store: Store, package_name: str, settings: Mapping[str, object],
                          secrets: Mapping[str, str]) -> Settings:
    store.run("""INSERT INTO package_settings (package_name,environment,settings_json,secrets_json,updated_at)
                 VALUES (?,?,?,?,?) ON CONFLICT(package_name,environment) DO UPDATE SET
                 settings_json=excluded.settings_json, secrets_json=excluded.secrets_json, updated_at=excluded.updated_at""",
              (package_name, environment_name(), json.dumps(dict(settings)), json.dumps(dict(secrets)), _now()))
    return package_settings(store, package_name)


def connection(store: Store, client_instance_id: str, package_name: str) -> Settings:
    row = store.one("SELECT * FROM connections WHERE client_instance_id=? AND package_name=?",
                    (client_instance_id, package_name))
    return _settings(row)


def save_connection(store: Store, client_instance_id: str, package_name: str, settings: Mapping[str, object],
                    secrets: Mapping[str, str] | None = None) -> Settings:
    store.run("""INSERT INTO connections (client_instance_id,package_name,settings_json,secrets_json,updated_at)
                 VALUES (?,?,?,?,?) ON CONFLICT(client_instance_id,package_name) DO UPDATE SET
                 settings_json=excluded.settings_json, secrets_json=excluded.secrets_json, updated_at=excluded.updated_at""",
              (client_instance_id, package_name, json.dumps(dict(settings)), json.dumps(dict(secrets or {})), _now()))
    return connection(store, client_instance_id, package_name)


def platform_setting(store: Store, key: str, default: str = "") -> str:
    row = store.one("SELECT value FROM platform_settings WHERE key=?", (key,))
    return row["value"] if row else default


def save_platform_setting(store: Store, key: str, value: str) -> None:
    store.run("""INSERT INTO platform_settings (key,value,updated_at) VALUES (?,?,?)
                 ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
              (key, value, _now()))


def base_url(store: Store) -> str:
    """Bob's public address, used for links and every package's sign-in callback."""
    fallback = os.getenv("BOB_PUBLIC_BASE_URL", "http://localhost:8000")
    return platform_setting(store, "base_url", fallback).rstrip("/")


def _settings(row) -> Settings:
    if not row:
        return Settings()
    return Settings(settings=json.loads(row["settings_json"] or "{}"), secrets=json.loads(row["secrets_json"] or "{}"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
