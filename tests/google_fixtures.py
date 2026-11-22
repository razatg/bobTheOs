"""Test data for Google Ads accounts (resources of the google-ads package), grants and sign-ins."""

import json

from packages.google_ads.web import SCHEMA as GOOGLE_SCHEMA

STAMP = "2026-10-11T00:00:00+00:00"


def google_schema(store):
    store.db.executescript(GOOGLE_SCHEMA)
    store.db.commit()


def add_google_account(store, client_id, resource_id, customer_id, name, *, active=1, settings=None, goals=None):
    store.run("INSERT OR IGNORE INTO client_packages (client_instance_id,package_name,enabled_by,created_at) "
              "VALUES (?,?,?,?)", (client_id, "google-ads", "test", STAMP))
    store.run("""INSERT INTO resources (id,client_instance_id,package_name,name,external_id,settings_json,goals_json,
                 is_active,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
              (resource_id, client_id, "google-ads", name, customer_id, json.dumps(settings or {}),
               json.dumps(goals or {}), active, "test", STAMP))
    return resource_id


def grant(store, user_id, resource_id, permission="read", can_schedule=0):
    store.run("""INSERT INTO resource_grants (user_id,resource_id,permission,can_schedule,granted_by,created_at)
                 VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,resource_id) DO UPDATE SET
                 permission=excluded.permission, can_schedule=excluded.can_schedule""",
              (user_id, resource_id, permission, can_schedule, "test", STAMP))


def connect_google(store, user_id, client_id, refresh_ref="secret:refresh", status="connected", connection_id=None):
    google_schema(store)
    store.run("""INSERT INTO google_ads_connections (id,user_id,client_instance_id,google_subject,google_email,
                 refresh_token_ref,scopes,status,last_verified_at,last_error,created_at,updated_at)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
              (connection_id or f"conn-{user_id}-{client_id}", user_id, client_id, None, None, refresh_ref,
               "https://www.googleapis.com/auth/adwords", status, None, None, STAMP, STAMP))


def configure_google_app(store, vault, *, developer_token="dev-token", client_id="client-id", client_secret="client-secret"):
    from packages.google_ads.web import save_app_settings

    return save_app_settings(store, vault, developer_token=developer_token, client_id=client_id, client_secret=client_secret)
