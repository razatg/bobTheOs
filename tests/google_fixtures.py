"""Test data for Google Ads accounts (resources of the google-ads package), grants and sign-ins."""

import json

from kernel.identity import sign_in
from pathlib import Path

from kernel.catalog.manifest import load_manifest_text

PACKAGE = "google-ads"
MANIFEST = Path(__file__).resolve().parents[1] / "packages" / "google_ads" / "package.yaml"


def manifest():
    return load_manifest_text(MANIFEST.read_text())


def sign_in_spec():
    return manifest().sign_in

STAMP = "2026-10-11T00:00:00+00:00"


def add_google_account(store, client_id, resource_id, customer_id, name, *, active=1, settings=None, goals=None):
    store.run("INSERT OR IGNORE INTO client_packages (client_instance_id,package_name,enabled_by,created_at) "
              "VALUES (?,?,?,?)", (client_id, "google-ads", "test", STAMP))
    store.run("""INSERT INTO resources (id,client_instance_id,package_name,name,external_id,settings_json,goals_json,
                 is_active,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
              (resource_id, client_id, "google-ads", name, customer_id, json.dumps(settings or {}),
               json.dumps(goals or {}), active, "test", STAMP))
    return resource_id


def grant(store, user_id, resource_id, permission="read"):
    store.run("""INSERT INTO resource_grants (user_id,resource_id,permission,granted_by,created_at)
                 VALUES (?,?,?,?,?) ON CONFLICT(user_id,resource_id) DO UPDATE SET
                 permission=excluded.permission""",
              (user_id, resource_id, permission, "test", STAMP))


def connect_google(store, user_id, client_id, refresh_ref="secret:refresh", status=sign_in.SIGNED_IN):
    """This user signed in to Google Ads for this client, with the refresh token kept at `refresh_ref`."""
    store.run("""INSERT INTO user_sign_ins (user_id,client_instance_id,plugin,token_ref,scopes,status,created_at,updated_at)
                 VALUES (?,?,?,?,?,?,?,?)""",
              (user_id, client_id, PACKAGE, refresh_ref, "https://www.googleapis.com/auth/adwords", status, STAMP, STAMP))


def configure_google_app(store, vault, *, developer_token="dev-token", client_id="client-id", client_secret="client-secret"):
    return sign_in.save_app(store, vault, PACKAGE, sign_in_spec(), {
        "developer_token": developer_token, "client_id": client_id, "client_secret": client_secret})


def manager_account(store, client_id):
    """The client's MCC as Google Ads' runs use it: its client setting, digits only (apply/main.py)."""
    from server.package_chat import client_settings
    saved = client_settings(store, client_id, manifest())
    return {"mcc_id": "".join(ch for ch in str(saved.get("mcc_id") or "") if ch.isdigit()),
            "mcc_name": str(saved.get("mcc_name") or "")}
