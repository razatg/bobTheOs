"""B5: threads and the ledger of typed posts."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel.memory import ledger
from tests.google_fixtures import manifest as google_manifest

POST_KINDS = google_manifest().ledger


class ClassifyTests(unittest.TestCase):
    def test_type_comes_from_what_ran_not_from_wording(self):
        self.assertEqual(ledger.classify({"bob_make_live", "bid-budget-validate"}, "Done.", POST_KINDS).kind, "receipt")
        self.assertEqual(ledger.classify({"bid-budget-validate"}, "Applied!", POST_KINDS).kind, "proposal")
        self.assertEqual(ledger.classify({"decision review"}, "", POST_KINDS).kind, "review")
        finding = ledger.classify({"brief"}, "See [[artifact:wiki/1112223333/report.md|Report]]", POST_KINDS)
        self.assertEqual((finding.kind, finding.refs), ("finding", ["wiki/1112223333/report.md"]))
        self.assertEqual(ledger.classify({"brief"}, "Spend rose 4%.", POST_KINDS).kind, "message")

    def test_thread_title_is_the_first_line_without_a_command(self):
        self.assertEqual(ledger.thread_title("/sch Weekly text ad review\nmore"), "Weekly text ad review")
        self.assertTrue(ledger.thread_title("x" * 90).endswith("…"))


class Runner:
    """Pretends Bob ran the given ./bob commands, then answers."""
    def __init__(self, commands, answer="Done."):
        self.commands, self.answer, self.calls = commands, answer, []

    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        self.calls.append(policy.environment)
        for command in self.commands:
            if command.startswith("bob_"):   # one of Bob's tools
                await emit({"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": command,
                                                             "status": "completed"}})
                continue
            await emit({"type": "item.completed", "item": {"type": "command_execution", "command": f"./bob {command}",
                                                         "status": "completed", "exit_code": 0}})
        return session_id or "thread-1", self.answer


class ThreadAndLedgerGatewayTests(unittest.TestCase):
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
                                                       "password": "a-secure-password", "client_name": "Test Client"})
        self.admin = {"X-CSRF-Token": r.json()["csrf"]}
        self.store = app.state.store
        self.client_id = self.store.one("SELECT id FROM client_instances")["id"]
        add_google_account(self.store, self.client_id, "demand", "1112223333", "Demand")
        add_google_account(self.store, self.client_id, "supply", "9998887777", "Supply")
        base_url = f"/api/admin/clients/{self.client_id}"
        self.users = {}
        for name, grants in (("ana", {"demand": "read_write"}), ("bo", {"demand": "read"}), ("cy", {"supply": "read"})):
            uid = self.client.post(f"{base_url}/users", headers=self.admin, json={
                "identifier": f"{name}@example.com", "password": f"{name}-password-123"}).json()["user"]["id"]
            for resource, permission in grants.items():
                self.client.post(f"{base_url}/resources/{resource}/grants", headers=self.admin,
                                 json={"user_id": uid, "permission": permission})
            self.users[name] = uid
        self.store.run("UPDATE users SET password_must_change=0")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def login(self, name):
        r = self.client.post("/auth/login", json={"identifier": f"{name}@example.com", "password": f"{name}-password-123"})
        return {"X-CSRF-Token": r.json()["csrf"]}

    def send(self, headers, cid, text):
        sent = self.client.post(f"/api/conversations/{cid}/messages", headers=headers, json={"content": text}).json()
        for _ in range(300):
            if self.client.get(f"/api/jobs/{sent['job_id']}").json()["status"] not in ("queued", "running"):
                return sent
            time.sleep(0.01)
        self.fail("job did not finish")

    def test_threads_start_new_after_a_day_away_and_new_chat_keeps_the_focus(self):
        ana = self.login("ana")
        first = self.client.post("/api/threads/open", headers=ana).json()
        self.assertTrue(first["created"])
        self.assertFalse(self.client.post("/api/threads/open", headers=ana).json()["created"])
        self.app.state.runner = Runner([])
        self.send(ana, first["id"], "Why did installs drop last week?\nDetails follow")
        threads = self.client.get("/api/conversations").json()
        self.assertEqual(threads[0]["title"], "Why did installs drop last week?")
        self.assertEqual(threads[0]["focus_name"], "Demand")
        stale = "2026-01-01T00:00:00+00:00"
        self.store.run("UPDATE conversations SET last_activity_at=? WHERE id=?", (stale, first["id"]))
        fresh = self.client.post("/api/threads/open", headers=ana).json()
        self.assertTrue(fresh["created"])
        self.assertNotEqual(fresh["id"], first["id"])
        self.assertEqual(fresh["resource_id"], "demand")
        new_chat = self.client.post("/api/conversations", headers=ana, json={"resource_id": "demand"}).json()
        self.assertNotIn(new_chat["id"], (first["id"], fresh["id"]))
        self.assertEqual(len(self.client.get("/api/conversations").json()), 3)

    def test_proposal_approval_and_receipt_are_typed_and_shared_with_users_of_that_account(self):
        ana = self.login("ana")
        cid = self.client.post("/api/threads/open", headers=ana).json()["id"]
        self.app.state.runner = Runner(["bid-budget-propose", "bid-budget-validate"], "Proposal ready for Demand.")
        self.send(ana, cid, "Propose budget changes")
        self.app.state.runner = Runner(["bob_make_live"], "Applied 2 changes.")
        self.send(ana, cid, "Yes, apply exactly that")
        messages = self.client.get(f"/api/conversations/{cid}").json()["messages"]
        self.assertEqual([m["kind"] for m in messages], ["message", "proposal", "approval", "receipt"])
        self.assertTrue(all(m["resource_id"] == "demand" for m in messages))

        # Bo may open Demand: he sees the typed posts, not Ana's plain messages. Cy (Supply only) sees nothing.
        self.login("bo")
        kinds = [p["kind"] for p in self.client.get("/api/ledger").json()]
        self.assertEqual(sorted(kinds), ["approval", "proposal", "receipt"])
        self.login("cy")
        self.assertEqual(self.client.get("/api/ledger").json(), [])

        # ./bob ledger gives Bob the same view, read-only, inside a conversation.
        import contextlib
        import io
        from kernel.runtime.cli import ledger_cli
        out = io.StringIO()
        with patch.dict(os.environ, {"BOB_SCHEDULE_USER_ID": self.users["bo"], "BOB_CLIENT_INSTANCE_ID": self.client_id}), \
                contextlib.redirect_stdout(out):
            ledger_cli(type("Args", (), {"kind": ["receipt"], "days": 7, "limit": 10})())
        posts = json.loads(out.getvalue())["posts"]
        self.assertEqual([(p["kind"], p["resource"], p["summary"]) for p in posts], [("receipt", "Demand", "Applied 2 changes.")])


if __name__ == "__main__":
    unittest.main()
