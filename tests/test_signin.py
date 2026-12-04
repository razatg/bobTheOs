"""Each client signs in with a password or with Google; each account is one or the other (server/signin.py)."""

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

CLIENT_ID = "bob-test.apps.googleusercontent.com"


def id_token(email, nonce, *, aud=CLIENT_ID, verified=True):
    claims = {"iss": "https://accounts.google.com", "aud": aud, "nonce": nonce, "exp": time.time() + 300,
              "email": email, "email_verified": verified}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


class SignInTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"BOB_METADATA_DB": str(root / "metadata.sqlite3"), "BOB_STATE_ROOT": str(root / "state"),
                                           "BOB_SECRET_ROOT": str(root / "secrets"), "ADMIN_BOOTSTRAP_SECRET": "test-bootstrap",
                                           "ADMIN_IDENTIFIER": "", "ADMIN_PASSWORD": ""})
        self.env.start()
        from server.app import app
        self.app = app
        self.admin = TestClient(app); self.admin.__enter__()
        r = self.admin.post("/auth/bootstrap", json={"secret": "test-bootstrap", "identifier": "admin",
                                                     "password": "a-secure-password", "client_name": "Test Client"})
        self.h = {"X-CSRF-Token": r.json()["csrf"]}
        self.admin.put("/api/admin/sign-in/google", headers=self.h,
                       json={"client_id": CLIENT_ID, "client_secret": "GOCSPX-test"}).raise_for_status()

    def tearDown(self):
        self.admin.__exit__(None, None, None); self.env.stop(); self.tmp.cleanup()

    def client(self, name, sign_in, identifier, **extra):
        r = self.admin.post("/api/admin/clients", headers=self.h, json={"name": name, "identifier": identifier,
                                                                         "password": extra.pop("password", ""),
                                                                         "sign_in": sign_in, **extra})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["client"]["id"]

    def invite(self, client_id):
        r = self.admin.post("/auth/invite", headers=self.h, json={"client_instance_id": client_id, "max_uses": 2})
        return r.json()["code"]

    def google(self, email, invite="", **token):
        """A browser going through Google sign-in; Google's token endpoint is faked."""
        browser = TestClient(self.app)
        start = browser.post("/auth/google/start", json={"invite": invite})
        if start.status_code != 200:
            return browser, start
        query = parse_qs(urlsplit(start.json()["url"]).query)
        self.assertEqual(query["scope"], ["openid email"])           # who they are, nothing more
        with patch("server.signin.exchange", return_value={"id_token": id_token(email, query["nonce"][0], **token)}):
            done = browser.get("/auth/google/callback", params={"code": "c", "state": query["state"][0]}, follow_redirects=False)
        return browser, done

    def test_an_invite_to_a_google_client_creates_a_google_account(self):
        cid = self.client("Acme", "google", "owner@acme.com", sign_in_domain="acme.com")
        browser, done = self.google("Ana@Acme.com", self.invite(cid))
        self.assertEqual((done.status_code, done.headers["location"]), (303, "/?signed_in=google"))
        session = browser.get("/auth/session").json()
        self.assertEqual((session["user"]["identifier"], session["user"]["sign_in"]), ("ana@acme.com", "google"))
        self.assertEqual(browser.get("/api/clients").json()["current"], cid)
        # Next time, Google alone signs them in; a password never does.
        again, done = self.google("ana@acme.com")
        self.assertEqual(done.headers["location"], "/?signed_in=google")
        r = TestClient(self.app).post("/auth/login", json={"identifier": "ana@acme.com", "password": "!google"})
        self.assertEqual(r.status_code, 401)
        self.assertIn("Google", r.json()["detail"])

    def test_google_refuses_what_it_should(self):
        google = self.client("Acme", "google", "owner@acme.com", sign_in_domain="acme.com")
        password = self.client("Beta", "password", "pat@beta.com", password="a-long-password-1")
        self.assertEqual(self.google("eve@gmail.com", self.invite(google))[1].headers["location"], "/?sign_in_error=domain")
        self.assertEqual(self.google("nobody@acme.com")[1].headers["location"], "/?sign_in_error=no_account")
        self.assertEqual(self.google("pat@beta.com")[1].headers["location"], "/?sign_in_error=password_account")
        self.assertEqual(self.google("ana@acme.com", self.invite(google), verified=False)[1].headers["location"],
                         "/?sign_in_error=google")
        self.assertEqual(self.google("ana@acme.com", self.invite(google), aud="someone-else")[1].headers["location"],
                         "/?sign_in_error=google")
        self.assertEqual(self.google("ana@acme.com", self.invite(password))[1].status_code, 400)  # password invite
        forged = TestClient(self.app).get("/auth/google/callback", params={"code": "c", "state": "made-up"},
                                          follow_redirects=False)
        self.assertEqual(forged.headers["location"], "/?sign_in_error=google")
        # A password invite can't be used for a Google client.
        r = TestClient(self.app).post("/auth/invite/redeem", json={"code": self.invite(google), "identifier": "x@acme.com",
                                                                   "password": "a-long-password-1"})
        self.assertEqual(r.status_code, 400)

    def test_admin_adds_google_people_by_email_and_never_mixes_methods(self):
        google = self.client("Acme", "google", "owner@acme.com", sign_in_domain="acme.com")
        password = self.client("Beta", "password", "pat@beta.com", password="a-long-password-1")
        added = self.admin.post(f"/api/admin/clients/{google}/users", headers=self.h, json={"identifier": "Raj@acme.com"})
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(self.google("raj@acme.com")[1].headers["location"], "/?signed_in=google")
        mixed = self.admin.post(f"/api/admin/clients/{google}/users", headers=self.h, json={"identifier": "pat@beta.com"})
        self.assertEqual(mixed.status_code, 409)
        mixed = self.admin.post(f"/api/admin/clients/{password}/users", headers=self.h, json={"identifier": "raj@acme.com"})
        self.assertEqual(mixed.status_code, 409)
        self.assertEqual(self.admin.post(f"/api/admin/clients/{google}/users", headers=self.h,
                                         json={"identifier": "eve@gmail.com"}).status_code, 400)

    def test_a_client_changes_method_only_when_no_one_would_be_locked_out(self):
        cid = self.client("Beta", "password", "pat@beta.com", password="a-long-password-1")
        detail = self.admin.get(f"/api/admin/clients/{cid}").json()["client"]
        change = {"name": detail["display_name"], "slug": detail["slug"], "sign_in": "google"}
        refused = self.admin.patch(f"/api/admin/clients/{cid}", headers=self.h, json=change)
        self.assertEqual(refused.status_code, 409)
        self.assertIn("pat@beta.com", refused.json()["detail"])
        # The member has signed in (so sessions point at the account): removing them still works.
        TestClient(self.app).post("/auth/login", json={"identifier": "pat@beta.com", "password": "a-long-password-1"})
        uid = next(u["id"] for u in self.admin.get(f"/api/admin/clients/{cid}").json()["users"])
        self.assertEqual(self.admin.delete(f"/api/admin/clients/{cid}/users/{uid}", headers=self.h).status_code, 200)
        changed = self.admin.patch(f"/api/admin/clients/{cid}", headers=self.h, json=change)
        self.assertEqual((changed.status_code, changed.json()["sign_in"]), (200, "google"))
        # Added back, the same account (and its chats) returns as a Google account.
        back = self.admin.post(f"/api/admin/clients/{cid}/users", headers=self.h, json={"identifier": "pat@beta.com"})
        self.assertEqual(back.json()["user"]["id"], uid)
        self.assertEqual(self.google("pat@beta.com")[1].headers["location"], "/?signed_in=google")

    def test_an_invite_code_says_how_its_workspace_signs_in_without_being_used(self):
        google = self.client("Acme", "google", "owner@acme.com", sign_in_domain="acme.com")
        password = self.client("Beta", "password", "pat@beta.com", password="a-long-password-1")
        code = self.invite(google)
        visitor = TestClient(self.app)
        for _ in range(3):                                              # checking never uses up a place
            self.assertEqual(visitor.post("/auth/invite/check", json={"code": code}).json(),
                             {"client_name": "Acme", "sign_in": "google", "domain": "acme.com"})
        self.assertEqual(visitor.post("/auth/invite/check", json={"code": self.invite(password)}).json()["sign_in"],
                         "password")
        for bad in ("", "made-up-code"):
            r = visitor.post("/auth/invite/check", json={"code": bad})
            self.assertEqual(r.status_code, 400)
            self.assertNotIn("Acme", r.text)
        self.assertEqual(self.google("ana@acme.com", code)[1].headers["location"], "/?signed_in=google")

    def test_someone_removed_from_every_client_cannot_sign_in(self):
        google = self.client("Acme", "google", "owner@acme.com", sign_in_domain="acme.com")
        password = self.client("Beta", "password", "pat@beta.com", password="a-long-password-1")
        self.google("owner@acme.com")                                   # signed in once, so the account is kept
        TestClient(self.app).post("/auth/login", json={"identifier": "pat@beta.com", "password": "a-long-password-1"})
        for cid in (google, password):
            for u in self.admin.get(f"/api/admin/clients/{cid}").json()["users"]:
                self.admin.delete(f"/api/admin/clients/{cid}/users/{u['id']}", headers=self.h).raise_for_status()
        self.assertEqual(self.google("owner@acme.com")[1].headers["location"], "/?sign_in_error=no_client")
        r = TestClient(self.app).post("/auth/login", json={"identifier": "pat@beta.com", "password": "a-long-password-1"})
        self.assertEqual(r.status_code, 403)
        self.assertIn("not in any workspace", r.json()["detail"])
        # The superadmin is in no client's member list but always gets in.
        r = TestClient(self.app).post("/auth/login", json={"identifier": "admin", "password": "a-secure-password"})
        self.assertEqual(r.status_code, 200)

    def test_the_sign_in_screen_offers_google_only_when_set_up(self):
        self.assertTrue(TestClient(self.app).get("/auth/session").json()["google_sign_in"])
        keys = self.admin.get("/api/admin/sign-in").json()
        self.assertTrue(keys["redirect_uri"].endswith("/auth/google/callback"))
        self.assertNotIn("GOCSPX", json.dumps(keys))                    # the secret never comes back


if __name__ == "__main__":
    unittest.main()
