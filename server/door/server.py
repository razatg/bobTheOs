"""The door: Bob as an MCP server people add to their own Claude or Codex (`<public url>/mcp`).

Every call carries a token from Bob's sign-in (server.door.oauth), so Bob knows the person and the client. The
tools are that person's own: the tool server a chat of theirs in Bob would get (server.door.connections), plus
the door's (server.door.tools). Calls pass through unchanged, except bob_make_live, which first gets the
person's approval from Bob (server.door.approvals).
"""

from __future__ import annotations

import json

import mcp_types as types
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.lowlevel.server import Server

from server.door import approvals, tools
from server.door.connections import Connections

NAME = "bob-growth-os"   # what apps call it; the name people give it when they add it
INSTRUCTIONS = (
    "Bob is the team's growth OS: its plugins, accounts and memory. Start with bob_accounts. Every plugin command "
    "runs on Bob, with bob_plugin_run; changes go live only with bob_make_live, after the person approves the exact "
    "proposal in Bob. Use Bob's tools as they are: a plugin is its tools, never code to read, patch or redo. If a "
    "result looks wrong, say so plainly and report it with bob_report_problem instead of working around it. For "
    "numbers the team will rely on, use Bob's tools (its analysis tools for questions the plugins don't answer "
    "directly); get a file with bob_file_get only when the person wants the file itself or needs it with files of "
    "their own. Save what the team should keep with bob_memory_save, after the person agrees. Never ask the person "
    "for keys or passwords.")


def build(connections: Connections, public_url: str) -> Server:
    async def list_tools(ctx, params) -> types.ListToolsResult:
        found = await _connection(connections)
        listed = await found.session.list_tools()
        own = [tool for tool in listed.tools if tool.name in found.tools]
        return types.ListToolsResult(tools=[*own, *tools.TOOLS])

    async def call_tool(ctx, params) -> types.CallToolResult:
        found = await _connection(connections)
        name, arguments = params.name, dict(params.arguments or {})
        if name in tools.NAMES:
            return _door_tool(found, name, arguments, public_url)
        if name not in found.tools:
            return _error(f"{name} is not one of your tools here: see bob_accounts")
        plugin = str(arguments.get("plugin") or "")
        if plugin and plugin not in tools.offered(found):
            return _error(f"{plugin} is not offered here: it is used in Bob itself. See bob_accounts for what is.")
        if name == "bob_make_live" and not await _approved(ctx, found, arguments, public_url):
            return _waiting(found, arguments, public_url)
        return await found.call(name, arguments)

    return Server(NAME, instructions=INSTRUCTIONS, on_list_tools=list_tools, on_call_tool=call_tool)


async def _connection(connections: Connections):
    grant = get_access_token()
    if grant is None:   # the library's middleware lets no call through without one; this is a second check
        raise PermissionError("sign in to Bob first")
    return await connections.get(grant.user_id, grant.client_instance_id, grant.client_id)


def _door_tool(found, name: str, arguments: dict, public_url: str) -> types.CallToolResult:
    try:
        result = tools.run(found, name, arguments, public_url)
    except tools.DoorToolError as exc:
        return _error(str(exc))
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result))],
                                structuredContent=result)


async def _approved(ctx, found, arguments: dict, public_url: str) -> bool:
    """Approved on Bob's page already, or now in the person's own app."""
    from server.door.tools import found_store

    if approvals.take_approved(found_store(), found, arguments):
        return True
    if not _can_ask(ctx):
        return False
    answer = await ctx.session.elicit_form(
        f"Make this live?\n\n{approvals.summary(found, arguments)}",
        {"type": "object", "properties": {"approve": {"type": "boolean", "title": "Approve these exact changes"}},
         "required": ["approve"]})
    return answer.action == "accept" and bool((answer.content or {}).get("approve"))


def _can_ask(ctx) -> bool:
    try:
        return ctx.session.check_client_capability(types.ClientCapabilities(elicitation=types.ElicitationCapability()))
    except Exception:   # an app that says nothing about it cannot be asked
        return False


def _waiting(found, arguments: dict, public_url: str) -> types.CallToolResult:
    from server.door.tools import found_store

    approval = approvals.ask(found_store(), found, arguments, approvals.summary(found, arguments))
    link = f"{public_url}/connect/approve/{approval}"
    return _error(f"Not sent: it needs the person's approval in Bob. Ask them to check the changes and approve them "
                  f"at {link} \nThen call bob_make_live again with the same arguments. If they decline, nothing is "
                  "sent.")


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)], isError=True)
