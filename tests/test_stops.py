"""A stuck tool can't take Bob's tool server down; a stopped turn keeps its context and says where it stopped."""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class ToolServerTests(unittest.TestCase):
    def test_a_bad_call_answers_with_its_reason_and_does_not_stop_the_others(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def calls():
            params = StdioServerParameters(command=sys.executable, args=["-m", "lib.bob.mcp.server"], cwd=str(ROOT))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    asks = [{"period": "last_month"}, {"from_date": "2026-10-01", "to_date": "2026-10-31"},
                            {"period": "not a period"}]
                    return await asyncio.wait_for(asyncio.gather(*(session.call_tool("bob_resolve_dates", a) for a in asks)), 30)

        with open(os.devnull, "w") as quiet, patch("sys.stderr", quiet):
            bad, good, worse = asyncio.run(calls())
        self.assertTrue(bad.is_error)
        self.assertIn("unknown period name: last_month", bad.content[0].text)
        self.assertFalse(good.is_error)
        self.assertTrue(worse.is_error)


class LabelTests(unittest.TestCase):
    def test_steps_carry_plain_words_for_the_waiting_line(self):
        from server.agent_runner import compact_codex_event

        tool = compact_codex_event({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "bob", "tool": "bob_resolve_dates"}})
        command = compact_codex_event({"type": "item.started", "item": {"type": "command_execution", "command": "./bob run irf monthly"}})
        self.assertEqual(tool["item"]["label"], "waiting on a date lookup")
        self.assertEqual(command["item"]["label"], "running ./bob run irf")


class TableAnswerTests(unittest.TestCase):
    def test_a_table_in_a_code_block_stays_and_code_still_goes(self):
        from server.app import sanitize_user_response

        answer = ("## 1. Overall\n\n```\n┌────────┬─────┐\n│ Metric │ Oct │\n├────────┼─────┤\n│ FTU    │ 9.1k│\n"
                  "└────────┴─────┘\n```\n\n```text\n| City | FTU |\n|---|---|\n| Pune | 3k |\n```\n\n"
                  "```\nimport pandas as pd\n```\nDone.")
        out = sanitize_user_response(answer)
        self.assertIn("│ FTU    │ 9.1k│", out)
        self.assertIn("| Pune | 3k |", out)
        self.assertNotIn("```", out)
        self.assertNotIn("import pandas", out)
        self.assertTrue(out.endswith("Done."))


class Stuck:
    """Starts a session and a date lookup, then hangs until stopped; like the real runner, whose process
    is killed on stop, it then fails."""
    def __init__(self, app):
        self.app, self.calls = app, []

    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        self.calls.append({"session_id": session_id, "prompt": prompt})
        await emit({"type": "thread.started", "thread_id": session_id or "kept-session"})
        await emit({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "bob", "tool": "bob_resolve_dates"}})
        while not (self.app.state.cancel.get(policy.job_id) and self.app.state.cancel[policy.job_id].is_set()):
            await asyncio.sleep(0.02)
        raise RuntimeError("agent exited -15")


class StopGatewayTests(unittest.TestCase):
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
        self.app, self.client = app, TestClient(app)
        self.client.__enter__()
        r = self.client.post("/auth/bootstrap", json={"secret": "test-bootstrap", "identifier": "admin",
                                                       "password": "a-secure-password", "client_name": "Test Client"})
        self.h = {"X-CSRF-Token": r.json()["csrf"]}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def test_stop_keeps_the_session_posts_where_it_stopped_and_records_the_brain(self):
        self.app.state.runner = Stuck(self.app)
        cid = self.client.post("/api/conversations", headers=self.h).json()["id"]
        job = self.client.post(f"/api/conversations/{cid}/messages", headers=self.h,
                               json={"content": "Scale IRF to Nov 30 and compare with Oct"}).json()["job_id"]
        time.sleep(0.2)
        self.assertEqual(self.client.post(f"/api/jobs/{job}/cancel", headers=self.h).status_code, 200)
        for _ in range(200):
            messages = self.client.get(f"/api/conversations/{cid}").json()["messages"]
            if any(m["role"] == "assistant" for m in messages):
                break
            time.sleep(0.02)
        note = messages[-1]["content"]
        self.assertTrue(note.startswith("Stopped after "), note)
        self.assertIn("while waiting on a date lookup", note)
        store = self.app.state.store
        self.assertEqual(store.one("SELECT agent_session_id FROM conversations WHERE id=?", (cid,))["agent_session_id"], "kept-session")
        self.assertEqual(store.one("SELECT brain FROM jobs WHERE id=?", (job,))["brain"], "codex")

    def test_hand_off_keeps_a_question_that_never_got_an_answer(self):
        from server.app import conversation_handoff
        from server.models import new_id, now

        store = self.app.state.store
        cid = self.client.post("/api/conversations", headers=self.h).json()["id"]
        for role, text in (("user", "Scale IRF to Nov 30"), ("user", "where did you get stuck?")):
            store.run("INSERT INTO messages (id,conversation_id,role,content,status,created_at) VALUES (?,?,?,?,?,?)",
                      (new_id(), cid, role, text, "completed", now()))
            time.sleep(0.01)
        handoff = conversation_handoff(store, cid, "current", None, "read")
        self.assertIn("User: Scale IRF to Nov 30", handoff)
        self.assertIn("[no answer: the turn was stopped or failed before Bob replied]", handoff)


if __name__ == "__main__":
    unittest.main()
