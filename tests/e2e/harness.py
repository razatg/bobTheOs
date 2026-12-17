"""Bob end to end: the real app over HTTP, a real plugin installed as an Admin installs one, and a scripted agent.

The scripted agent stands in for Claude or Codex and nothing else. Each turn it runs a script the journey gives
it, and a script works only through what a real agent has: Bob's MCP tool server, started exactly as Bob starts
it for that turn (server.agent_runner.bob_mcp_server), and `./bob` in the conversation's workspace with the
turn's shell environment. Everything between the person and the plugin is Bob's own code.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from tests.e2e.platform import APP_ID, APP_SECRET, PARTNER_KEY, Account, Platform

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = Path(__file__).resolve().parent / "plugin"
PASSWORD = "a-secure-password-1"


class ScriptError(AssertionError):
    pass


@dataclass
class Turn:
    """What one turn of the scripted agent can do: Bob's tools and its shell, as a real agent can."""
    workspace: Path
    environment: dict[str, str]
    emit: object
    tools: list[str]
    session: object = None
    log: list[dict] = field(default_factory=list)
    error: BaseException | None = None       # what stopped the turn, if anything (a failed check in a script)

    async def tool(self, name: str, **arguments) -> dict:
        if name not in self.tools:
            raise ScriptError(f"{name} is not one of this turn's tools: {sorted(self.tools)}")
        call = {"type": "mcp_tool_call", "server": "bob", "tool": name, "arguments": arguments}   # as Codex reports it
        await self.emit({"type": "item.started", "item": call})
        result = await self.session.call_tool(name, arguments)
        text = "\n".join(getattr(part, "text", "") for part in result.content)
        try:
            value = json.loads(text) if text else {}
        except ValueError:
            value = {"text": text}
        if result.is_error:
            value = {"error": text}
        await self.emit({"type": "item.completed", "item": {**call, "status": "failed" if result.is_error else "completed"}})
        self.log.append({"tool": name, "arguments": arguments, "result": value})
        return value

    async def shell(self, *words: str) -> tuple[int, str]:
        """`./bob <words>` in the workspace, as the agent's shell runs it."""
        launcher = self.workspace / "bob"
        command = [str(launcher), *words] if launcher.exists() else [sys.executable, str(ROOT / "lib" / "datapull.py"), *words]
        from server.agent_runner import AgentRunner
        env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "TZ") if os.environ.get(key)}
        env.update({key: str(value) for key, value in self.environment.items()
                    if key in (*AgentRunner.SHELL_ENV_KEYS, "BOB_METADATA_DB") and value})
        env["PYTHONPATH"] = str(ROOT)
        process = await asyncio.create_subprocess_exec(*command, cwd=self.workspace, env=env,
                                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        output = (await process.communicate())[0].decode()
        item = {"type": "command_execution", "tool": "bob", "subcommand": words[0] if words else "",
                "command": "./bob " + " ".join(words), "aggregated_output": output,
                "status": "completed" if process.returncode == 0 else "failed", "exit_code": process.returncode}
        await self.emit({"type": "item.completed", "item": item})
        from server.agent_runner import normalized_bob_error
        error = normalized_bob_error({"type": "item.completed", "item": item})
        if error:
            await self.emit(error)
        self.log.append({"shell": words, "exit_code": process.returncode, "output": output})
        return process.returncode, output


class Browser:
    """One person's cookies, sent through the shared client; the Admin's (the client's own) are put back after."""

    def __init__(self, client):
        self.client, self.cookies = client, {}

    def _send(self, method: str, url: str, **kwargs):
        theirs = dict(self.client.cookies)
        self.client.cookies.clear()
        self.client.cookies.update(self.cookies)
        try:
            return getattr(self.client, method)(url, **kwargs)
        finally:
            self.cookies = dict(self.client.cookies)
            self.client.cookies.clear()
            self.client.cookies.update(theirs)

    def get(self, url: str, **kwargs):
        return self._send("get", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self._send("post", url, **kwargs)


class Person(dict):
    """A signed-in person: their CSRF header (pass it as headers) and their own browser session."""

    def __init__(self, headers: dict[str, str], client):
        super().__init__(headers)
        self.client = client


class ScriptedAgent:
    """Bob's runner, replaced: each turn runs the next script queued by the journey."""

    def __init__(self):
        self.scripts: deque = deque()
        self.turns: list[Turn] = []
        self.prompts: list[str] = []
        self.outside: dict[str, str] = {}   # where Bob's tool server finds the outside world (e.g. BOB_GITHUB_URL)

    def then(self, script) -> None:
        self.scripts.append(script)

    async def run(self, backend, session_id, prompt, workspace, policy, emit, cancel_event=None):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from server.agent_runner import bob_mcp_server

        self.prompts.append(prompt)
        if not self.scripts:
            raise ScriptError("the journey sent a message without saying what the agent does")
        script = self.scripts.popleft()
        environment = {**(policy.environment or {}), **(policy.credentials or {})}
        command, args, cwd, tools = bob_mcp_server(environment)
        at = args.index("-m") - 1                                      # before `python -m lib.bob.mcp.server`
        args = [*args[:at], *(f"{key}={value}" for key, value in self.outside.items()), *args[at:]]
        turn = Turn(Path(workspace), environment, emit, tools)
        self.turns.append(turn)
        await emit({"type": "thread.started", "thread_id": session_id or f"scripted-{len(self.turns)}"})
        try:
            async with stdio_client(StdioServerParameters(command=command, args=args, cwd=cwd)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    turn.session = session
                    reply = await script(turn)
        except BaseExceptionGroup as group:       # the MCP client's task group hides what really failed
            turn.error = _first_leaf(group)
            raise turn.error from None
        except BaseException as exc:
            turn.error = exc
            raise
        return session_id or f"scripted-{len(self.turns)}", reply


def plugin_files(platform_url: str, secure_url: str) -> dict[str, bytes]:
    """The example plugin's files, pointed at this run's platform."""
    files = {}
    for path in sorted(PLUGIN.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            text = path.read_bytes()
            if path.name == "package.yaml":
                text = text.replace(b"{SECURE_PLATFORM}", secure_url.encode()).replace(b"{PLATFORM}", platform_url.encode())
            files[path.relative_to(PLUGIN).as_posix()] = text
    return files


def plugin_zip(folder: Path, platform_url: str, secure_url: str) -> Path:
    """The example plugin as an Admin would upload it."""
    target = folder / "e2e-ads.zip"
    with zipfile.ZipFile(target, "w") as archive:
        for name, body in plugin_files(platform_url, secure_url).items():
            archive.writestr(name, body)
    return target


class Journey(unittest.TestCase):
    """One fresh Bob, one platform, an Admin and a client with two people: Asha (read & write) and Ravi (read)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.platform = Platform(accounts={"111111": Account(100.0, _days(10, 3)), "222222": Account(250.0, _days(40, 9))})
        self.platform_url = self.platform.start(certificates=_certificates())
        env = {"SSL_CERT_FILE": str(self.platform.certificate),          # Bob trusts the platform's own certificate
               "BOB_METADATA_DB": str(base / "metadata.sqlite3"), "BOB_STATE_ROOT": str(base / "state"),
               "BOB_SECRET_ROOT": str(base / "secrets"), "ADMIN_BOOTSTRAP_SECRET": "e2e-bootstrap",
               "ADMIN_IDENTIFIER": "", "ADMIN_PASSWORD": "", **self.more_environment()}
        self.env = patch.dict(os.environ, env)
        self.env.start()
        from server import app as gateway
        self.state = patch.object(gateway, "STATE_ROOT", (base / "state").resolve())
        self.state.start()
        self.app = gateway.app
        self.client = self.start_bob()
        self.agent = ScriptedAgent()
        self.app.state.runner = self.agent
        self.base = base
        self.admin = {"X-CSRF-Token": self._ok(self.client.post("/auth/bootstrap", json={
            "secret": "e2e-bootstrap", "identifier": "admin", "password": PASSWORD, "client_name": "Acme"}))["csrf"]}
        self.client_id = self.app.state.store.one("SELECT id FROM client_instances")["id"]

    def more_environment(self) -> dict[str, str]:
        return {}

    def start_bob(self):
        """Bob in this process, behind the test client: its chat jobs run in that client's event loop."""
        from fastapi.testclient import TestClient
        client = TestClient(self.app)
        client.__enter__()
        return client

    def stop_bob(self) -> None:
        self.client.__exit__(None, None, None)

    def tearDown(self):
        self.stop_bob()
        self.platform.stop()
        self.state.stop()
        self.env.stop()
        self.tmp.cleanup()

    # ---------------------------------------------------------------- the Admin, through Bob's own pages' API
    def _ok(self, response, status: int = 200):
        self.assertEqual(response.status_code, status, response.text)
        return response.json() if response.content else {}

    def install_plugin(self) -> dict:
        """Upload, test and publish the plugin, as an Admin does on the Packages page."""
        archive = plugin_zip(self.base, self.platform_url, self.platform.secure_url)
        uploaded = self._ok(self.client.post("/api/admin/packages?filename=e2e-ads.zip", headers=self.admin,
                                             content=archive.read_bytes()))
        tested = self._ok(self.client.post(f"/api/admin/packages/{uploaded['id']}/test", headers=self.admin))
        self.assertEqual(tested["status"], "tested", json.dumps(tested.get("test"), indent=1)[:3000])
        return self._ok(self.client.post(f"/api/admin/packages/{uploaded['id']}/publish", headers=self.admin))

    def set_up_client(self) -> dict[str, str]:
        """Switch the plugin on for the client, enter its key and app, add both accounts and two people."""
        base = f"/api/admin/clients/{self.client_id}"
        self._ok(self.client.put(f"{base}/packages/e2e-ads/enabled", headers=self.admin, json={"enabled": True}))
        self._ok(self.client.put(f"{base}/packages/e2e-ads/connection", headers=self.admin,
                                 json={"secrets": {"E2E_ADS_PARTNER_KEY": PARTNER_KEY}}))
        self._ok(self.client.put("/api/admin/plugins/e2e-ads/sign-in-app", headers=self.admin,
                                 json={"values": {"client_id": APP_ID, "client_secret": APP_SECRET}}))
        accounts = {}
        for name, external in (("Main", "111111"), ("Second", "222222")):
            accounts[name] = self._ok(self.client.post(f"{base}/resources", headers=self.admin, json={
                "package_name": "e2e-ads", "name": name, "external_id": external}))["id"]
        people = {}
        for person in ("asha", "ravi"):
            self._ok(self.client.post(f"{base}/users", headers=self.admin, json={"identifier": person, "password": PASSWORD}))
            people[person] = self.app.state.store.one("SELECT id FROM users WHERE email_or_identifier=?", (person,))["id"]
        self.app.state.store.run("UPDATE users SET password_must_change=0")
        self.grant(accounts["Main"], people["asha"], "read_write")
        self.grant(accounts["Main"], people["ravi"], "read")
        self.accounts, self.people = accounts, people
        return accounts

    def grant(self, resource: str, user: str, permission: str) -> None:
        self._ok(self.client.post(f"/api/admin/clients/{self.client_id}/resources/{resource}/grants",
                                  headers=self.admin, json={"user_id": user, "permission": permission}))

    # ---------------------------------------------------------------- a person, through the chat's API
    def login(self, person: str) -> "Person":
        """The person's own browser: their own cookies, on the app's one running client (Bob's chat jobs run in
        the background of that client's event loop)."""
        browser = Browser(self.client)
        csrf = self._ok(browser.post("/auth/login", json={"identifier": person, "password": PASSWORD}))["csrf"]
        return Person({"X-CSRF-Token": csrf}, client=browser)

    def sign_in(self, person: str, headers: dict[str, str]) -> None:
        """The person signs in to the platform: Bob's start, the platform's page, Bob's callback."""
        started = self._ok(headers.client.post(f"/api/plugins/e2e-ads/sign-in/start?client_instance_id={self.client_id}",
                                               headers=headers))
        url = urlparse(started["authorization_url"])
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", f"{self.platform.secure_url}/authorize")
        state = parse_qs(url.query)["state"][0]
        done = headers.client.get("/api/sign-in/callback", params={"code": self.platform.code_for(person), "state": state},
                               follow_redirects=False)
        self.assertEqual(done.status_code, 303)
        self.assertIn("sign_in=success", done.headers["location"])

    def conversation(self, headers: dict[str, str], account: str | None = None) -> str:
        body = {"resource_id": account} if account else {}
        return self._ok(headers.client.post("/api/conversations", headers=headers, json=body))["id"]

    def say(self, headers: dict[str, str], conversation: str, text: str, script) -> dict:
        """Send a message; the agent runs `script` for that turn. Returns the job and Bob's reply."""
        self.agent.then(script)
        sent = self._ok(headers.client.post(f"/api/conversations/{conversation}/messages", headers=headers,
                                         json={"content": text}))
        for _ in range(600):
            job = headers.client.get(f"/api/jobs/{sent['job_id']}", headers=headers).json()
            if job["status"] not in ("queued", "running"):
                break
            time.sleep(0.05)
        messages = headers.client.get(f"/api/conversations/{conversation}", headers=headers).json()["messages"]
        turn = self.agent.turns[-1]
        if turn.error is not None:     # a check in the script failed, or the agent's tools broke: show that
            raise turn.error
        return {"job": job, "reply": messages[-1]["content"] if messages else "", "turn": turn}


_CERTIFICATES: tempfile.TemporaryDirectory | None = None


def _certificates() -> Path:
    """The platform's certificate folder, one per test run (removed when the run ends)."""
    global _CERTIFICATES
    if _CERTIFICATES is None:
        _CERTIFICATES = tempfile.TemporaryDirectory(prefix="bob-e2e-tls-")
    return Path(_CERTIFICATES.name)


def _first_leaf(group: BaseExceptionGroup) -> BaseException:
    while isinstance(group, BaseExceptionGroup):
        group = group.exceptions[0]
    return group


def _days(spend: int, clicks: int) -> list[dict]:
    return [{"date": f"2026-11-{day:02d}", "spend": spend + day, "clicks": clicks + day} for day in range(1, 15)]


def saved_proposal(output: str) -> dict[str, str]:
    """What Bob tells the agent to make a saved proposal live with: its plan and approval hash."""
    found = re.search(r"bob_make_live with plan (\S+) and approval_hash (\w+)", output)
    if not found:
        raise ScriptError(f"no proposal saved in:\n{output}")
    return {"plan": found[1], "approval_hash": found[2]}
