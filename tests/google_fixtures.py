"""Test data: accounts (resources of a plugin named google-ads), grants and sign-ins, written straight to Bob's
database. Google Ads itself is a plugin in its own repository; nothing here needs it."""

import json

from kernel.identity import sign_in

PACKAGE = "google-ads"   # a plugin name only: these rows need no plugin installed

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
