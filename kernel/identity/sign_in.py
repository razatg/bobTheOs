"""Each user's own sign-in to a plugin's service, for any plugin whose manifest declares `sign_in`.

OAuth 2 with PKCE. The Admin enters Bob's app with the service once per environment (the manifest's `app`
fields, kept as package settings, secrets in the vault). Each user then signs in for each client they work
in; Bob keeps their refresh token in the vault and hands it, with the app, only to that plugin's runs for
that user (kernel.runtime.handover). One callback address serves every plugin.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from kernel.catalog.manifest import SignInSpec
from kernel.identity import connections as conn

CALLBACK_PATH = "/api/sign-in/callback"
SIGNED_IN, SIGN_IN_AGAIN, NOT_SIGNED_IN = "signed_in", "sign_in_again", "not_signed_in"
TRANSACTION_MINUTES = 10
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS user_sign_ins (
  user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, plugin TEXT NOT NULL,
  token_ref TEXT NOT NULL, scopes TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, last_error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(user_id, client_instance_id, plugin),
  FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS sign_in_transactions (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, plugin TEXT NOT NULL,
  state_hash TEXT NOT NULL UNIQUE, verifier_ref TEXT NOT NULL, return_to TEXT NOT NULL,
  expires_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL
);
"""


class Vault(Protocol):
    def put(self, value: str) -> str: ...
    def get(self, ref: str) -> str: ...


class SignInError(Exception):
    """Signing in cannot start or finish; the message says why, for the person signing in."""


def redirect_uri(store) -> str:
    """The one address every plugin's OAuth app registers for Bob."""
    return os.getenv("BOB_SIGN_IN_REDIRECT_URI") or conn.base_url(store) + CALLBACK_PATH


# ---------------------------------------------------------------- the app (once per environment, by the Admin)

def app_view(store, plugin: str, spec: SignInSpec) -> dict[str, object]:
    """The app form: each field, its saved value (never a secret's), and where to register Bob."""
    saved = conn.package_settings(store, plugin)
    fields = [{"name": name, "label": label, "secret": name in spec.app_secrets,
               "value": "" if name in spec.app_secrets else str(saved.settings.get(name) or ""),
               "saved": bool(saved.secrets.get(name) if name in spec.app_secrets else saved.settings.get(name))}
              for name, label in spec.app.items()]
    return {"fields": fields, "configured": all(f["saved"] for f in fields), "redirect_uri": redirect_uri(store),
            "environment": conn.environment_name(), "base_url": conn.base_url(store)}


def save_app(store, vault: Vault, plugin: str, spec: SignInSpec, values: dict[str, str]) -> dict[str, object]:
    """Save the fields given; a blank field keeps what was saved. Unknown fields are refused."""
    unknown = set(values) - set(spec.app)
    if unknown:
        raise SignInError(f"{plugin} has no app field {', '.join(sorted(unknown))}")
    saved = conn.package_settings(store, plugin)
    settings, kept = dict(saved.settings), dict(saved.secrets)
    for name, value in ((k, str(v).strip()) for k, v in values.items()):
        if value and name in spec.app_secrets:
            kept[name] = vault.put(value)
        elif value:
            settings[name] = value
    conn.save_package_settings(store, plugin, settings, kept)
    return app_view(store, plugin, spec)


def app_values(store, vault: Vault, plugin: str, spec: SignInSpec) -> dict[str, str] | None:
    """Every app field's value, or None until the Admin has saved them all."""
    saved = conn.package_settings(store, plugin)
    values = {name: vault.get(saved.secrets[name]) if name in spec.app_secrets and saved.secrets.get(name)
              else str(saved.settings.get(name) or "") for name in spec.app}
    return values if all(values.values()) else None


# ---------------------------------------------------------------- each user's sign-in

def status(store, user_id: str, client_instance_id: str, plugin: str) -> str:
    row = store.one("SELECT status FROM user_sign_ins WHERE user_id=? AND client_instance_id=? AND plugin=?",
                    (user_id, client_instance_id, plugin))
    return row["status"] if row else NOT_SIGNED_IN


def values(store, vault: Vault, user_id: str, client_instance_id: str, plugin: str,
           spec: SignInSpec) -> dict[str, str] | None:
    """The app and this user's refresh token, for their runs of this plugin; None when not signed in."""
    row = store.one("SELECT token_ref FROM user_sign_ins WHERE user_id=? AND client_instance_id=? AND plugin=? "
                    "AND status=?", (user_id, client_instance_id, plugin, SIGNED_IN))
    app = app_values(store, vault, plugin, spec)
    if not row or not app:
        return None
    return {**app, "refresh_token": vault.get(row["token_ref"])}


def ask_again(store, user_id: str, client_instance_id: str, plugin: str, reason: str) -> bool:
    """Stop using this user's sign-in until they sign in again. False when they had none."""
    changed = store.run("UPDATE user_sign_ins SET status=?, last_error=?, updated_at=? WHERE user_id=? AND "
                        "client_instance_id=? AND plugin=?",
                        (SIGN_IN_AGAIN, reason, _now(), user_id, client_instance_id, plugin))
    return bool(changed.rowcount)


def start(store, vault: Vault, user_id: str, client_instance_id: str, plugin: str, spec: SignInSpec,
          return_to: str) -> str:
    """The service's sign-in address for this user. The state is kept only as a hash, and lasts minutes."""
    app = app_values(store, vault, plugin, spec)
    if not app:
        raise SignInError(f"an Admin has not set up {plugin}'s app in Bob yet")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=TRANSACTION_MINUTES)).isoformat()
    store.run("INSERT INTO sign_in_transactions VALUES (?,?,?,?,?,?,?,?,?,?)",
              (uuid.uuid4().hex, user_id, client_instance_id, plugin, _hash(state), vault.put(verifier), return_to,
               expires, "pending", _now()))
    query = {**spec.params, "client_id": app["client_id"], "redirect_uri": redirect_uri(store),
             "response_type": "code", "scope": " ".join(spec.scopes), "state": state,
             "code_challenge": _challenge(verifier), "code_challenge_method": "S256"}
    return spec.authorize_url + "?" + urlencode(query)


def pending(store, state: str | None):
    """The sign-in this callback finishes, while it is pending and not expired; else None."""
    tx = store.one("SELECT * FROM sign_in_transactions WHERE state_hash=? AND status='pending'",
                   (_hash(state),)) if state else None
    return tx if tx and tx["expires_at"] >= _now() else None


def finish(store, vault: Vault, tx, spec: SignInSpec, code: str | None) -> bool:
    """Trade the code for a refresh token and keep it. Each transaction is used once, whatever happens."""
    token = _exchange(store, vault, tx, spec, code) if code else None
    store.run("UPDATE sign_in_transactions SET status=? WHERE id=?", ("used" if token else "failed", tx["id"]))
    if not token:
        return False
    store.run("""INSERT INTO user_sign_ins (user_id,client_instance_id,plugin,token_ref,scopes,status,last_error,
                 created_at,updated_at) VALUES (?,?,?,?,?,?,NULL,?,?) ON CONFLICT(user_id,client_instance_id,plugin)
                 DO UPDATE SET token_ref=excluded.token_ref, scopes=excluded.scopes, status=excluded.status,
                 last_error=NULL, updated_at=excluded.updated_at""",
              (tx["user_id"], tx["client_instance_id"], tx["plugin"], vault.put(token["refresh_token"]),
               str(token.get("scope") or " ".join(spec.scopes)), SIGNED_IN, _now(), _now()))
    return True


def return_address(store, tx, outcome: str) -> str:
    """Back where sign-in started, with the outcome. Only ever one of this Bob's own addresses."""
    parts = urlsplit(tx["return_to"] if tx else "/")
    query = dict(parse_qsl(parts.query, keep_blank_values=True), sign_in=outcome)
    origin = (parts.scheme, parts.netloc) if _own_address(store, parts) else ("", "")
    return urlunsplit((*origin, parts.path or "/", urlencode(query), ""))


def _exchange(store, vault: Vault, tx, spec: SignInSpec, code: str) -> dict | None:
    app = app_values(store, vault, tx["plugin"], spec)
    if not app:
        return None
    body = urlencode({"code": code, "client_id": app["client_id"], "client_secret": app["client_secret"],
                      "redirect_uri": redirect_uri(store), "grant_type": "authorization_code",
                      "code_verifier": vault.get(tx["verifier_ref"])}).encode()
    request = Request(spec.token_url, data=body, method="POST",
                      headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            token = json.loads(response.read().decode())
    except (HTTPError, URLError, TimeoutError, ValueError):
        return None
    return token if isinstance(token, dict) and token.get("refresh_token") else None


def _own_address(store, parts) -> bool:
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return False
    return (parts.hostname or "") in LOCAL_HOSTS or parts.netloc == urlsplit(conn.base_url(store)).netloc


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
