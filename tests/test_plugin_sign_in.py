"""Each user's own sign-in to a plugin's service (kernel.identity.sign_in), the same for every plugin whose
manifest declares `sign_in`. These use a made-up plugin, not Google, so nothing here leans on one service."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.identity import sign_in
from server.models import Store

MANIFEST = """
name: socials
use_when: test
sign_in:
  oauth2:
    authorize_url: https://auth.example/authorize
    token_url: https://auth.example/token
    scopes: [ads_read, ads_write]
    params: {prompt: consent}
  app:
    client_id: App ID
    client_secret: App secret
    api_version: {label: API version}
"""
SPEC = load_manifest_text(MANIFEST).sign_in


class Vault:
    def __init__(self):
        self.values = {}

    def put(self, value):
        ref = f"secret:{len(self.values)}"
        self.values[ref] = value
        return ref

    def get(self, ref):
        return self.values[ref]


def token_reply(body):
    return patch.object(sign_in, "urlopen", return_value=io.BytesIO(json.dumps(body).encode()))


class SignInManifestTests(unittest.TestCase):
    def test_a_plugin_declares_how_users_sign_in_and_what_the_admin_enters(self):
        self.assertEqual(SPEC.scopes, ("ads_read", "ads_write"))
        self.assertEqual(SPEC.params, {"prompt": "consent"})
        self.assertEqual(list(SPEC.app), ["client_id", "client_secret", "api_version"])
        self.assertEqual(SPEC.app_secrets, ("client_secret",))   # always a secret, even unmarked
        again = load_manifest_text(f"name: socials\nuse_when: test\nsign_in: {json.dumps(SPEC.to_dict())}\n")
        self.assertEqual(again.sign_in, SPEC)

    def test_a_sign_in_needs_https_addresses_and_an_app_id_and_secret(self):
        for old, new, message in (("https://auth.example/authorize", "http://auth.example/authorize", "https"),
                                  ("    client_secret: App secret\n", "", "client_secret"),
                                  ("    scopes: [ads_read, ads_write]\n", "", "scopes")):
            with self.subTest(message), self.assertRaisesRegex(ManifestError, message):
                load_manifest_text(MANIFEST.replace(old, new))
        with self.assertRaisesRegex(ManifestError, "oauth2"):
            load_manifest_text("name: thing\nuse_when: test\nsign_in: per-user\n")


class SignInTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "bob.sqlite3")
        self.vault = Vault()
        for user in ("ana", "ben"):
            self.store.run("INSERT INTO users (id,email_or_identifier,password_hash,role,status,created_at) "
                           "VALUES (?,?,?,?,?,?)", (user, user, "x", "member", "approved", "now"))
        for client in ("acme", "zeta"):
            self.store.run("INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) "
                           "VALUES (?,?,?,?,?,?)", (client, client, client, client, "active", "now"))

    def tearDown(self):
        self.tmp.cleanup()

    def set_up_app(self):
        return sign_in.save_app(self.store, self.vault, "socials", SPEC,
                                {"client_id": "app-1", "client_secret": "s3cret", "api_version": "v2"})

    def sign_in(self, user="ana", client="acme", token="refresh-1"):
        url = sign_in.start(self.store, self.vault, user, client, "socials", SPEC,
                            "http://localhost:8000/?conversation=c1")
        state = parse_qs(urlsplit(url).query)["state"][0]
        tx = sign_in.pending(self.store, state)
        with token_reply({"refresh_token": token, "scope": "ads_read ads_write"}):
            return sign_in.finish(self.store, self.vault, tx, SPEC, "code-1"), state

    def test_the_admins_app_keeps_secrets_in_the_vault_and_never_shows_them(self):
        view = self.set_up_app()
        self.assertTrue(view["configured"])
        self.assertNotIn("s3cret", json.dumps(view))
        self.assertNotIn("s3cret", json.dumps([dict(r) for r in self.store.all("SELECT * FROM package_settings")]))
        sign_in.save_app(self.store, self.vault, "socials", SPEC, {"client_secret": ""})   # blank keeps it
        self.assertEqual(sign_in.app_values(self.store, self.vault, "socials", SPEC)["client_secret"], "s3cret")
        with self.assertRaises(sign_in.SignInError):
            sign_in.save_app(self.store, self.vault, "socials", SPEC, {"password": "x"})

    def test_no_one_signs_in_before_the_app_is_set_up(self):
        with self.assertRaisesRegex(sign_in.SignInError, "Admin"):
            sign_in.start(self.store, self.vault, "ana", "acme", "socials", SPEC, "/")

    def test_signing_in_uses_pkce_and_keeps_only_a_hash_of_the_state(self):
        self.set_up_app()
        url = sign_in.start(self.store, self.vault, "ana", "acme", "socials", SPEC, "/")
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.assertTrue(url.startswith("https://auth.example/authorize?"))
        self.assertEqual((query["client_id"], query["scope"], query["prompt"], query["code_challenge_method"]),
                         ("app-1", "ads_read ads_write", "consent", "S256"))
        self.assertTrue(query["redirect_uri"].endswith(sign_in.CALLBACK_PATH))
        stored = json.dumps([dict(r) for r in self.store.all("SELECT * FROM sign_in_transactions")])
        self.assertNotIn(query["state"], stored)

    def test_a_sign_in_is_kept_for_that_user_client_and_plugin_only(self):
        self.set_up_app()
        self.assertTrue(self.sign_in()[0])
        values = sign_in.values(self.store, self.vault, "ana", "acme", "socials", SPEC)
        self.assertEqual(values, {"client_id": "app-1", "client_secret": "s3cret", "api_version": "v2",
                                  "refresh_token": "refresh-1"})
        for user, client, plugin in (("ben", "acme", "socials"), ("ana", "zeta", "socials"), ("ana", "acme", "other")):
            self.assertIsNone(sign_in.values(self.store, self.vault, user, client, plugin, SPEC))
        self.assertNotIn("refresh-1", json.dumps([dict(r) for r in self.store.all("SELECT * FROM user_sign_ins")]))

    def test_each_sign_in_attempt_is_used_once_and_expires(self):
        self.set_up_app()
        _, state = self.sign_in()
        self.assertIsNone(sign_in.pending(self.store, state))
        url = sign_in.start(self.store, self.vault, "ana", "acme", "socials", SPEC, "/")
        late = parse_qs(urlsplit(url).query)["state"][0]
        self.store.run("UPDATE sign_in_transactions SET expires_at='2000-01-01T00:00:00+00:00' WHERE status='pending'")
        self.assertIsNone(sign_in.pending(self.store, late))
        self.assertIsNone(sign_in.pending(self.store, None))

    def test_a_reply_without_a_refresh_token_signs_no_one_in(self):
        self.set_up_app()
        for reply in ({"access_token": "short-lived"}, ["junk"]):
            url = sign_in.start(self.store, self.vault, "ana", "acme", "socials", SPEC, "/")
            tx = sign_in.pending(self.store, parse_qs(urlsplit(url).query)["state"][0])
            with token_reply(reply):
                self.assertFalse(sign_in.finish(self.store, self.vault, tx, SPEC, "code"))
        self.assertEqual(sign_in.status(self.store, "ana", "acme", "socials"), sign_in.NOT_SIGNED_IN)

    def test_asked_to_sign_in_again_bob_stops_using_the_old_sign_in_until_they_do(self):
        self.set_up_app()
        self.assertFalse(sign_in.ask_again(self.store, "ana", "acme", "socials", "renew"))
        self.sign_in()
        self.assertTrue(sign_in.ask_again(self.store, "ana", "acme", "socials", "renew"))
        self.assertEqual(sign_in.status(self.store, "ana", "acme", "socials"), sign_in.SIGN_IN_AGAIN)
        self.assertIsNone(sign_in.values(self.store, self.vault, "ana", "acme", "socials", SPEC))
        self.sign_in(token="refresh-2")
        self.assertEqual(sign_in.values(self.store, self.vault, "ana", "acme", "socials", SPEC)["refresh_token"],
                         "refresh-2")


if __name__ == "__main__":
    unittest.main()
