"""One connected app (a person's Claude or Codex, for one client) is one Bob conversation, and while it is in use
it has Bob's own tool server, started exactly as for a turn of a chat in Bob (server.app.prepare_turn and
server.agent_runner.bob_mcp_server): the same scope, keys, sign-ins, permission checks and receipts. The door
passes calls through to it; nothing about a tool is written twice.

A connection's tool server stops after IDLE_SECONDS without a call, and its keys go with it; the next call
starts it again, with the person's grants as they are then.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from server.door import store as door

IDLE_SECONDS = 30 * 60


def builtin_names() -> set[str]:
    """Bob's own features shipped as built-in plugins (JTBD's scheduler, Plugin Builder): parts of Bob's app, never
    offered through the door."""
    from kernel.catalog.builtin import builtin_packages
    from server import app as bob
    return {package.manifest().name for package in builtin_packages(bob.ROOT / "packages")}


@dataclass
class Connection:
    user_id: str
    client_instance_id: str
    app: str
    conversation: dict
    job_id: str
    secret_dir: Path
    workspace: Path = Path()
    environment: dict = field(default_factory=dict)
    scope: object = None
    tools: list[str] = field(default_factory=list)
    session: object = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    error: str = ""
    last_used: float = 0.0
    task: asyncio.Task | None = None

    async def call(self, name: str, arguments: dict):
        self.last_used = door.now()
        answer = await self.session.call_tool(name, arguments)
        _log(self.job_id, name, arguments, answer)
        return answer


class Connections:
    def __init__(self, app_state):
        self.state = app_state
        self.open: dict[tuple[str, str, str], Connection] = {}
        self.lock = asyncio.Lock()

    async def get(self, user_id: str, client_instance_id: str, app: str) -> Connection:
        key = (user_id, client_instance_id, app)
        async with self.lock:
            found = self.open.get(key)
            if found is None or found.stop.is_set():
                found = self.open[key] = await self._start(user_id, client_instance_id, app)
        await found.ready.wait()
        if found.error:
            self.open.pop(key, None)
            raise RuntimeError(found.error)
        found.last_used = door.now()
        return found

    async def close_idle(self) -> None:
        for key, found in list(self.open.items()):
            if door.now() - found.last_used > IDLE_SECONDS:
                await self._close(key)

    async def close_all(self) -> None:
        for key in list(self.open):
            await self._close(key)

    async def _close(self, key) -> None:
        found = self.open.pop(key, None)
        if found is None:
            return
        found.stop.set()
        if found.task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(found.task, 10)
        shutil.rmtree(found.secret_dir, ignore_errors=True)
        self.state.store.run("UPDATE jobs SET status='completed', completed_at=? WHERE id=? AND status='running'",
                             (_iso(), found.job_id))

    async def _start(self, user_id: str, client_instance_id: str, app: str) -> Connection:
        from server import app as bob

        store = self.state.store
        conversation = _conversation(store, user_id, client_instance_id, app)
        job_id = _job(store, conversation["id"], app)
        found = Connection(user_id, client_instance_id, app, conversation, job_id,
                           bob.job_secret_root(bob.app) / job_id, last_used=door.now())
        found.scope, found.workspace, _, found.environment = bob.prepare_turn(
            store, conversation, conversation["id"], job_id, found.secret_dir)
        found.task = asyncio.create_task(_serve(found))
        return found


async def _serve(found: Connection) -> None:
    """Bob's tool server for this connection, as a chat's turn starts it, until the connection closes."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from server.agent_runner import bob_mcp_server

    command, args, cwd, tools = bob_mcp_server(found.environment)
    from lib.bob.mcp.tools import BOB_TOOLS
    builtin = builtin_names()
    found.tools = [name for name in tools if BOB_TOOLS.get(name) not in builtin]
    try:
        async with stdio_client(StdioServerParameters(command=command, args=args, cwd=cwd)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                found.session = session
                found.ready.set()
                await found.stop.wait()
    except Exception as exc:   # the next call reports it and starts again
        found.error = f"Bob's tools did not start: {exc}"
    finally:
        found.stop.set()
        found.ready.set()


def _conversation(store, user_id: str, client_instance_id: str, app: str) -> dict:
    """This app's conversation for this person in this client: made once, then the same one."""
    from server.models import new_id

    row = store.one("SELECT c.* FROM door_connections d JOIN conversations c ON c.id=d.conversation_id WHERE "
                    "d.user_id=? AND d.client_instance_id=? AND d.client_id=?", (user_id, client_instance_id, app))
    if row:
        return dict(row)
    info = store.one("SELECT info_json FROM door_apps WHERE client_id=?", (app,))
    name = (json.loads(info["info_json"]).get("client_name") if info else "") or "your AI"
    cid, at = new_id(), _iso()
    store.run("INSERT INTO conversations (id,user_id,client_instance_id,resource_id,workspace_id,title,created_at,"
              "last_activity_at,kind) VALUES (?,?,?,?,?,?,?,?,?)",
              (cid, user_id, client_instance_id, None, new_id(), f"From {name}", at, at, "door"))
    store.run("INSERT INTO door_connections VALUES (?,?,?,?)", (user_id, client_instance_id, app, cid))
    return dict(store.one("SELECT * FROM conversations WHERE id=?", (cid,)))


def _job(store, conversation_id: str, app: str) -> str:
    """A job for the time the connection is open, so it shows in the Admin's Sessions like any chat's turn."""
    from server.models import new_id

    message, job, at = new_id(), new_id(), _iso()
    store.run("INSERT INTO messages (id,conversation_id,role,content,status,created_at) VALUES (?,?,?,?,?,?)",
              (message, conversation_id, "user", "Connected through bob-growth-os", "completed", at))
    store.run("INSERT INTO jobs (id,conversation_id,message_id,status,started_at,created_at) VALUES (?,?,?,?,?,?)",
              (job, conversation_id, message, "running", at, at))
    return job


def _log(job_id: str, name: str, arguments: dict, answer) -> None:
    """The call, in the job's record as a chat's turn keeps it: a saved page's account and steps, and the plugins
    used in the Admin's Sessions, come from there (kernel.memory.provenance)."""
    from server import app as bob
    from server.agent_runner import compact_codex_event

    item = {"type": "mcp_tool_call", "server": "bob", "tool": name, "arguments": arguments,
            "status": "failed" if answer.is_error else "completed",
            "exit_code": (answer.structured_content or {}).get("exit_code")}
    bob.app.state.store.event(job_id, "agent", compact_codex_event({"type": "item.completed", "item": item}))


def _iso() -> str:
    from server.models import now
    return now()
