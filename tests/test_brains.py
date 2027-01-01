"""B6: replaceable brains (Codex or Claude Code)."""

import asyncio
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from server.agent_runner import AgentRunner, ExecutionPolicy
from server.brain_events import ClaudeEvents
from server.claude_runner import claude_command
from server.codex_runner import codex_command

TOKEN = "sk-ant-oat01-" + "x" * 60


class TranslateTests(unittest.TestCase):
    def test_claude_events_become_the_events_bob_records(self):
        t = ClaudeEvents()
        self.assertEqual(t({"type": "system", "subtype": "init", "session_id": "s-1"}),
                         [{"type": "thread.started", "thread_id": "s-1"}])
        started = t({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "./bob bid-budget-apply --plan x"}},
            {"type": "tool_use", "id": "b", "name": "mcp__bob__bob_schedule_create", "input": {"title": "t"}}]}})
        self.assertEqual([e["type"] for e in started], ["item.completed", "item.started", "item.started"])
        done = t({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "a", "is_error": True,
             "content": "BOB_ERROR_CODE=SIGN_IN_REQUIRED\nExit code 2"},
            {"type": "tool_result", "tool_use_id": "b", "content": [{"type": "text", "text": "ok"}]}]}})
        command, tool = done[0]["item"], done[1]["item"]
        self.assertEqual((command["type"], command["exit_code"], command["status"]), ("command_execution", 2, "failed"))
        self.assertIn("SIGN_IN_REQUIRED", command["aggregated_output"])
        self.assertEqual((tool["type"], tool["server"], tool["tool"], tool["status"]),
                         ("mcp_tool_call", "bob", "bob_schedule_create", "completed"))
        end = t({"type": "result", "subtype": "success", "is_error": False, "result": "All done.", "session_id": "s-1",
                 "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 5, "output_tokens": 7}})
        self.assertEqual(end[0], {"type": "turn.completed", "usage": {"input_tokens": 105, "cached_input_tokens": 90, "output_tokens": 7}})
        self.assertEqual(end[1], {"type": "result", "result": "All done."})
        self.assertEqual((t.failed, t.reasons), (False, []))

    def test_failed_run_is_an_error_not_an_answer(self):
        t = ClaudeEvents()
        out = t({"type": "result", "subtype": "success", "is_error": True, "result": "Failed to authenticate", "usage": {}})
        self.assertEqual(out, [{"type": "error", "message": "Failed to authenticate"}])   # no answer, no empty usage
        self.assertTrue(t.failed)


class CommandTests(unittest.TestCase):
    def policy(self, **extra):
        return ExecutionPolicy(model="claude-opus-5-5", environment={"BOB_STATE_ROOT": "/tmp/state", "BOB_CLIENT_INSTANCE_ID": "c1",
                                                                     "BOB_SCHEDULE_USER_ID": "u1"},
                               credentials={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}, **extra)

    def test_minimal_environment_never_carries_container_secrets(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-api-should-not-pass", "ADMIN_PASSWORD": "secret",
                                     }):
            args, env = claude_command(AgentRunner(), "sess-9", "hello", "/tmp/ws", self.policy())
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("ADMIN_PASSWORD", env)
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], TOKEN)
        self.assertEqual((env["BOB_CLIENT_INSTANCE_ID"], env["DISABLE_UPDATES"]), ("c1", "1"))
        self.assertEqual(args[args.index("--resume") + 1], "sess-9")
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-5")
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertTrue(any("Read(//" in rule for rule in settings["permissions"]["deny"]))
        mcp = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["bob"]
        self.assertTrue(any(arg.startswith("PYTHONPATH=") for arg in mcp["args"]))
        self.assertNotIn(TOKEN, " ".join(mcp["args"]))

    def test_a_resumed_turn_gets_the_same_policy_as_the_first_on_every_brain(self):
        """A resumed session may forget its sandbox (Codex 0.180 fell back to read-only), so each turn says it."""
        def policy_options(args, session):
            dropped = {"--resume", "resume", "--cd", "--add-dir", session, "hi"}
            kept, skip = [], False
            for arg in args:
                if skip:
                    skip = False
                elif arg in ("--resume", "--cd", "--add-dir"):
                    skip = True        # new-conversation and resume options, with their value
                elif arg not in dropped:
                    kept.append(arg)
            return kept

        for name, command in (("claude", claude_command), ("codex", codex_command)):
            with self.subTest(brain=name), patch.object(AgentRunner, "_hosted_sandbox_available", return_value=True):
                first, _ = command(AgentRunner(), None, "hi", "/tmp/ws", self.policy())
                resumed, _ = command(AgentRunner(), "sess-9", "hi", "/tmp/ws", self.policy())
                self.assertIn("sess-9", resumed)
                self.assertEqual(policy_options(first, "sess-9"), policy_options(resumed, "sess-9"))
                if name == "codex":
                    self.assertIn('sandbox_mode="workspace-write"', resumed)

    def test_the_sandbox_is_always_on(self):
        with patch.dict(os.environ, {"BOB_RUNTIME": "desktop"}):  # the old switch no longer turns it off
            args, _ = claude_command(AgentRunner(), None, "hi", "/tmp/ws", self.policy())
        sandbox = json.loads(args[args.index("--settings") + 1])["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
seen = {"api_key": "ANTHROPIC_API_KEY" in os.environ, "token": bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")),
        "resume": "--resume" in sys.argv}
open(os.environ["FAKE_OUT"], "w").write(json.dumps(seen))
for event in [
    {"type": "system", "subtype": "init", "session_id": "claude-sess"},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": "Bash", "input": {"command": "./bob brief"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "Installs fell 4%.", "usage": {"input_tokens": 3, "output_tokens": 2}},
]:
    print(json.dumps(event), flush=True)
'''


class RunnerTests(unittest.TestCase):
    def test_runner_drives_claude_and_returns_its_session_and_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text(FAKE_CLAUDE)
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            out = Path(tmp) / "seen.json"
            events = []

            async def emit(event):
                events.append(event)

            policy = ExecutionPolicy(model="claude-opus-5-5", environment={}, credentials={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN})
            with patch.dict(os.environ, {"BOB_CLAUDE_BIN": str(fake), "ANTHROPIC_API_KEY": "nope",
                                         "PATH": os.environ["PATH"]}), \
                    patch("server.claude_runner.PASSTHROUGH", ("PATH", "HOME", "FAKE_OUT")), \
                    patch.dict(os.environ, {"FAKE_OUT": str(out)}):
                sid, final = asyncio.run(AgentRunner().run("claude", None, "why?", tmp, policy, emit))
            self.assertEqual((sid, final), ("claude-sess", "Installs fell 4%."))
            self.assertEqual(json.loads(out.read_text()), {"api_key": False, "token": True, "resume": False})
            command = next(e for e in events if e.get("type") == "item.completed")["item"]
            self.assertEqual((command["command"], command["exit_code"]), ("./bob brief", 0))


class BrainGatewayTests(unittest.TestCase):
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
        from tests.test_hosted_gateway import FakeRunner
        self.app, self.client = app, TestClient(app)
        self.client.__enter__()
        r = self.client.post("/auth/bootstrap", json={"secret": "test-bootstrap", "identifier": "admin",
                                                       "password": "a-secure-password", "client_name": "Test Client"})
        self.h = {"X-CSRF-Token": r.json()["csrf"]}
        self.client_id = app.state.store.one("SELECT id FROM client_instances")["id"]
        self.runner = app.state.runner = FakeRunner()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.tmp.cleanup()

    def send(self, cid, text):
        sent = self.client.post(f"/api/conversations/{cid}/messages", headers=self.h, json={"content": text}).json()
        for _ in range(300):
            if self.client.get(f"/api/jobs/{sent['job_id']}").json()["status"] not in ("queued", "running"):
                return
            time.sleep(0.01)

    def test_plan_first_is_a_client_setting_each_turn_gets(self):
        base = f"/api/admin/clients/{self.client_id}/brain"
        self.assertTrue(self.client.get(base, headers=self.h).json()["plan_required"])   # on until turned off
        thread = self.client.post("/api/conversations", headers=self.h).json()["id"]
        self.send(thread, "hello")
        self.assertEqual(self.runner.calls[-1]["environment"]["BOB_PLAN_REQUIRED"], "1")
        off = self.client.put(base, headers=self.h, json={"brain": "codex", "model": "", "plan_required": False}).json()
        self.assertFalse(off["plan_required"])
        self.send(thread, "again")
        self.assertEqual(self.runner.calls[-1]["environment"]["BOB_PLAN_REQUIRED"], "0")

    def test_admin_switches_a_client_to_claude_and_threads_follow(self):
        base = f"/api/admin/clients/{self.client_id}/brain"
        refused = self.client.put(base, headers=self.h, json={"brain": "claude"})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.client.put("/api/admin/brains/claude", headers=self.h, json={"token": "nonsense"}).status_code, 400)
        api_key = self.client.put("/api/admin/brains/claude", headers=self.h, json={"token": "sk-ant-api03-" + "y" * 60})
        self.assertEqual(api_key.status_code, 400)
        self.assertIn("API key", api_key.json()["detail"])
        wrapped = TOKEN[:30] + "\n  " + TOKEN[30:] + "\n"  # as copied from a wrapped terminal line
        saved = self.client.put("/api/admin/brains/claude", headers=self.h, json={"token": wrapped}).json()
        ref = self.app.state.store.one("SELECT value FROM platform_settings WHERE key='claude_oauth_token_ref'")
        self.assertEqual(self.app.state.secrets.get(ref["value"]), TOKEN)
        self.assertTrue(saved["ready"])
        self.assertNotIn(TOKEN, json.dumps(self.client.get("/api/admin/brains", headers=self.h).json()))

        codex_thread = self.client.post("/api/conversations", headers=self.h).json()["id"]
        self.send(codex_thread, "hello")
        self.app.state.store.run("UPDATE conversations SET agent_session_id='codex-thread' WHERE id=?", (codex_thread,))
        self.assertEqual(self.runner.calls[-1]["backend"], "codex")

        switched = self.client.put(base, headers=self.h, json={"brain": "claude", "model": ""}).json()
        self.assertEqual(switched["brain"], "claude")
        self.send(codex_thread, "and now?")
        call = self.runner.calls[-1]
        self.assertEqual((call["backend"], call["session_id"]), ("claude", None))  # old Codex session is not resumed
        row = self.app.state.store.one("SELECT agent_backend FROM conversations WHERE id=?", (codex_thread,))
        self.assertEqual(row["agent_backend"], "claude")
        new_thread = self.client.post("/api/conversations", headers=self.h).json()["id"]
        self.assertEqual(self.app.state.store.one("SELECT agent_backend FROM conversations WHERE id=?", (new_thread,))["agent_backend"], "claude")
        info = self.client.get("/api/agent-info", params={"conversation_id": new_thread}).json()
        self.assertEqual(info["model"], "CLAUDE / claude-opus-5-5")

    def test_one_model_field_saves_the_chosen_brains_model(self):
        base = f"/api/admin/clients/{self.client_id}/brain"
        self.client.put("/api/admin/brains/claude", headers=self.h, json={"token": TOKEN})
        codex = self.client.put(base, headers=self.h, json={"brain": "codex", "model": " gpt-5.6-terra "}).json()
        self.assertEqual(codex["models"]["codex"], {"model": "gpt-5.6-terra", "default": "gpt-5.6-luna"})
        claude = self.client.put(base, headers=self.h, json={"brain": "claude", "model": "claude-sonnet-5-5"}).json()
        self.assertEqual(claude["models"]["claude"]["model"], "claude-sonnet-5-5")
        self.assertEqual(claude["models"]["codex"]["model"], "gpt-5.6-terra")  # each brain keeps its own
        thread = self.client.post("/api/conversations", headers=self.h).json()["id"]
        info = self.client.get("/api/agent-info", params={"conversation_id": thread}).json()
        self.assertEqual(info["model"], "CLAUDE / claude-sonnet-5-5")
        # Editing the client no longer touches its model: the Brain panel is the one place to set it.
        self.client.patch(f"/api/admin/clients/{self.client_id}", headers=self.h,
                          json={"name": "Test Client", "slug": "test-client", "codex_model": ""})
        self.assertEqual(self.client.get(base, headers=self.h).json()["models"]["codex"]["model"], "gpt-5.6-terra")


if __name__ == "__main__":
    unittest.main()


class ClaudeCheckTests(unittest.TestCase):
    def test_check_reports_whether_the_token_works(self):
        from server.brains import run_claude_check

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "claude"
            fake.write_text('#!/bin/sh\nif [ "$CLAUDE_CODE_OAUTH_TOKEN" = good ]; then echo \'{"is_error":false,"result":"OK"}\'; '
                            'else echo \'{"is_error":true,"result":"Invalid API key"}\'; exit 1; fi\n')
            fake.chmod(0o755)
            with patch.dict(os.environ, {"BOB_CLAUDE_BIN": str(fake)}):
                ok = asyncio.run(run_claude_check({"CLAUDE_CODE_OAUTH_TOKEN": "good"}, "claude-sonnet-5-5"))
                bad = asyncio.run(run_claude_check({"CLAUDE_CODE_OAUTH_TOKEN": "bad"}, "claude-sonnet-5-5"))
        self.assertEqual((ok["ok"], ok["message"]), (True, "Claude answered on claude-sonnet-5-5: OK"))
        self.assertEqual((bad["ok"], bad["message"]), (False, "Invalid API key"))


class SignInReturnAddressTests(unittest.TestCase):
    def test_sign_in_returns_to_the_address_it_started_from_and_never_elsewhere(self):
        from kernel.identity import sign_in

        def location(return_to):
            with patch.object(sign_in.conn, "base_url", return_value="https://bob.example.com"):
                return sign_in.return_address(object(), {"return_to": return_to}, "success")

        self.assertEqual(location("http://localhost:8000/?conversation=c1"),
                         "http://localhost:8000/?conversation=c1&sign_in=success")
        self.assertEqual(location("https://bob.example.com/?conversation=c1"),
                         "https://bob.example.com/?conversation=c1&sign_in=success")
        self.assertEqual(location("https://evil.example.net/?conversation=c1"), "/?conversation=c1&sign_in=success")
        self.assertEqual(location("/?conversation=c1"), "/?conversation=c1&sign_in=success")
