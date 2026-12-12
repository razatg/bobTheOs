"""A user can belong to several clients and switch between them; threads and packages follow."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class MultiClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {
            "BOB_METADATA_DB": str(base / "metadata.sqlite3"), "BOB_STATE_ROOT": str(base / "state"),
            "BOB_SECRET_ROOT": str(base / "secrets"), "ADMIN_BOOTSTRAP_SECRET": "test-bootstrap",
            "ADMIN_IDENTIFIER": "", "ADMIN_PASSWORD": ""}, clear=False)
        self.env.start()
        from fastapi.testclient import TestClient
        from server.app import app
        from tests.google_fixtures import add_google_account
        self.app, self.client = app, TestClient(app)
        self.client.__enter__()
        r = self.client.post("/auth/bootstrap", json={"secret": "test-bootstrap", "identifier": "admin",
                                                       "password": "a-secure-password", "client_name": "Alpha"})
        self.h = {"X-CSRF-Token": r.json()["csrf"]}
        s = app.state.store
        self.alpha = s.one("SELECT id FROM client_instances")["id"]
        self.beta = self._beta()
        add_google_account(s, self.alpha, "alpha-acct", "1112223333", "Alpha Demand")
        add_google_account(s, self.beta, "beta-acct", "9998887777", "Beta Demand")

    def _beta(self):
        from server.models import new_id, now
        cid = new_id()
        self.app.state.store.run("INSERT INTO client_instances (id,slug,display_name,worker_ref,status,created_at) VALUES (?,?,?,?,?,?)",
                                 (cid, "beta", "Beta", cid, "active", now()))
        return cid

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def test_same_user_in_two_clients_switches_and_sees_only_that_clients_work(self):
        made = self.client.post(f"/api/admin/clients/{self.alpha}/users", headers=self.h,
                                json={"identifier": "ana@example.com", "password": "ana-password-123"}).json()
        uid = made["user"]["id"]
        joined = self.client.post(f"/api/admin/clients/{self.beta}/users", headers=self.h,
                                  json={"identifier": "ana@example.com"}).json()
        self.assertEqual((joined["user"]["id"], joined["joined_existing"]), (uid, True))
        again = self.client.post(f"/api/admin/clients/{self.beta}/users", headers=self.h, json={"identifier": "ana@example.com"})
        self.assertEqual(again.status_code, 409)
        for client, resource in ((self.alpha, "alpha-acct"), (self.beta, "beta-acct")):
            self.client.post(f"/api/admin/clients/{client}/resources/{resource}/grants", headers=self.h,
                             json={"user_id": uid, "permission": "read"})
        self.app.state.store.run("UPDATE users SET password_must_change=0")

        login = self.client.post("/auth/login", json={"identifier": "ana@example.com", "password": "ana-password-123"}).json()
        ana = {"X-CSRF-Token": login["csrf"]}
        clients = self.client.get("/api/clients").json()
        self.assertEqual(sorted(c["name"] for c in clients["clients"]), ["Alpha", "Beta"])
        first = clients["current"]
        alpha_thread = self.client.post("/api/threads/open", headers=ana).json()["id"]
        self.app.state.store.run("INSERT INTO client_packages VALUES (?,?,?,?)", (first, "irf", "test", "now"))
        packages = {p["name"]: p for p in self.client.get("/api/packages").json()}
        # Every package switched on for the client is listed, with what is missing when it can't be used. Neither
        # is installed here: accounts kept for one (google-ads) don't make it usable, and it offers no sign-in.
        self.assertEqual(sorted(packages), ["google-ads", "irf"])
        self.assertEqual((packages["google-ads"]["state"], packages["irf"]["state"]), ("not_live", "not_live"))
        self.assertNotIn("sign_in", packages["google-ads"])

        other = self.beta if first == self.alpha else self.alpha
        self.assertEqual(self.client.post("/api/clients/current", headers=ana, json={"client_id": other}).status_code, 200)
        self.assertEqual(self.client.get("/api/clients").json()["current"], other)
        self.assertNotIn(alpha_thread, [t["id"] for t in self.client.get("/api/conversations").json()])
        expected = "Beta Demand" if other == self.beta else "Alpha Demand"
        self.assertEqual(self.client.get("/api/packages").json()[0]["resources"][0]["name"], expected)
        self.assertEqual(self.client.post("/api/clients/current", headers=ana, json={"client_id": "nope"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()


class NewClientWithExistingUserTests(MultiClientTests):
    def test_new_client_can_start_with_a_user_from_another_client(self):
        self.client.post(f"/api/admin/clients/{self.alpha}/users", headers=self.h,
                         json={"identifier": "owner@example.com", "password": "owner-password-123"})
        created = self.client.post("/api/admin/clients", headers=self.h,
                                   json={"name": "Ownly", "slug": "ownly", "identifier": "owner@example.com"})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertTrue(created.json()["user"]["existing"])
        new_user = self.client.post("/api/admin/clients", headers=self.h,
                                    json={"name": "Gamma", "slug": "gamma", "identifier": "new@example.com"})
        self.assertEqual(new_user.status_code, 400)  # a brand-new user still needs a password
        self.app.state.store.run("UPDATE users SET password_must_change=0")
        login = self.client.post("/auth/login", json={"identifier": "owner@example.com", "password": "owner-password-123"})
        self.assertEqual(login.status_code, 200)  # their password did not change
        self.assertIn("Ownly", [c["name"] for c in self.client.get("/api/clients").json()["clients"]])
