"""Read Meta ads through Meta's Ads MCP server (https://mcp.facebook.com/ads), read-only.

Commands (run by Bob with the plugin's token as META_ACCESS_TOKEN):
  accounts                          the ad accounts the token can see
  report --level L --period P [--vs previous] [--by day] [--breakdown publisher_platform] [--args '{...}']
                                    numbers, prepared the same way every time (tools/report.py); the account
                                    is this resource's (BOB_RESOURCE_ID) unless --account names another
  tools                             the reading tools, with their arguments
  call TOOL --args '{"k": "v"}'     run one reading tool

Only reading tools are ever called: a fixed list plus Meta's `ads_get_*` / `ads_insights_*` names, and never a
name that creates, edits, activates, pauses or deletes. The token never leaves this process except to Meta.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import string
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

SERVER = "https://mcp.facebook.com/ads"
PROTOCOL = "2025-06-18"
TIMEOUT = 120
PRINT_LIMIT = 15000
READ_TOOLS = frozenset({"ads_library_search", "ads_get_field_context"})
READ_PREFIXES = ("ads_get_", "ads_insights_")
WRITE_WORDS = frozenset({"create", "update", "edit", "activate", "pause", "delete", "remove", "boost", "set",
                         "add", "upload", "duplicate", "archive", "publish", "send", "apply", "copy"})
TOKEN_HELP = ("Your Admin needs to enter a new Meta system-user token (Employee role, ads_read and "
              "ads_mcp_management) on the client's PLUGINS → meta-ads → CONNECTION.")


class MetaError(Exception):
    """A problem to tell the person in plain words."""


def is_read_tool(name: str) -> bool:
    """A Meta tool that only reads: listed, or named ads_get_* / ads_insights_*, and no word of its name a change."""
    if WRITE_WORDS & set(name.lower().split("_")):
        return False
    return name in READ_TOOLS or name.startswith(READ_PREFIXES)


class MetaAds:
    """A minimal MCP client over HTTP: initialize once, then JSON-RPC requests in one session."""

    def __init__(self, token: str, transport: httpx.BaseTransport | None = None, server: str = SERVER):
        if not token.strip():
            raise MetaError("meta-ads is not connected for this client. " + TOKEN_HELP)
        self.server = server
        self.http = httpx.Client(timeout=TIMEOUT, transport=transport, headers={
            "Authorization": f"Bearer {token.strip()}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", "User-Agent": "bob-meta-ads/1"})
        self.session = ""
        self.next_id = 0
        # Meta asks for one id per conversation on every tool call; a run is Bob's unit, so one per run.
        self.conversation = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20))

    def close(self) -> None:
        self.http.close()

    def start(self) -> None:
        self._request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                     "clientInfo": {"name": "bob-meta-ads", "version": "1"}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tools(self) -> list[dict]:
        found, cursor = [], None
        while True:
            page = self._request("tools/list", {"cursor": cursor} if cursor else {})
            found += [tool for tool in page.get("tools", []) if is_read_tool(str(tool.get("name", "")))]
            cursor = page.get("nextCursor")
            if not cursor:
                return found

    def call(self, name: str, arguments: dict) -> dict:
        if not is_read_tool(name):
            raise MetaError(f"{name} is not a reading tool. meta-ads is read-only: make changes in Ads Manager.")
        arguments = {**arguments, "client_conversation_id": arguments.get("client_conversation_id") or self.conversation}
        return self._request("tools/call", {"name": name, "arguments": arguments})

    def answer(self, name: str, arguments: dict) -> dict:
        """A reading tool's answer as data (its structured content, else its text parsed as JSON)."""
        result = self.call(name, arguments)
        if result.get("isError"):
            raise MetaError(f"Meta couldn't do that: {result_text(result)[:2000]}")
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        try:
            return json.loads(result_text(result))
        except ValueError as exc:
            raise MetaError(f"Meta's answer to {name} wasn't data Bob could read") from exc

    def _request(self, method: str, params: dict) -> dict:
        self.next_id += 1
        reply = self._post({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        message = _matching(reply, self.next_id)
        if "error" in message:
            raise MetaError(f"Meta refused {method}: {message['error'].get('message', message['error'])}")
        return message.get("result") or {}

    def _post(self, body: dict) -> httpx.Response:
        headers = {"Mcp-Session-Id": self.session} if self.session else {}
        if self.session:
            headers["MCP-Protocol-Version"] = PROTOCOL
        try:
            reply = self.http.post(self.server, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise MetaError(f"Couldn't reach Meta ({type(exc).__name__}). Try again in a minute.") from exc
        if reply.status_code in (401, 403):
            raise MetaError(f"Meta refused the token ({_refusal(reply)}). " + TOKEN_HELP)
        if reply.status_code == 429:
            raise MetaError("Meta's rate limit was reached. Wait a few minutes and ask again.")
        if reply.status_code >= 400:
            raise MetaError(f"Meta answered {reply.status_code}: {reply.text[:300]}")
        self.session = reply.headers.get("mcp-session-id", self.session)
        return reply


def _refusal(reply: httpx.Response) -> str:
    """Meta's own reason for refusing ("Missing Permissions", "restricted to certain users", …), else a guess."""
    try:
        body = reply.json()
    except ValueError:
        body = {}
    error = body.get("error") if isinstance(body, dict) else None
    reason = (error.get("message") if isinstance(error, dict) else error) or \
        (body.get("title") if isinstance(body, dict) else None) or "expired, revoked, or missing a permission"
    return re.sub(r"EAA[A-Za-z0-9]+", "<token>", str(reason))[:300]


def _matching(reply: httpx.Response, request_id: int) -> dict:
    """The JSON-RPC message answering request_id, from a JSON body or an event stream."""
    if "text/event-stream" in reply.headers.get("content-type", ""):
        messages = []
        for line in reply.text.splitlines():
            if line.startswith("data:"):
                try:
                    messages.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
    else:
        try:
            body = reply.json()
        except ValueError as exc:
            raise MetaError("Meta sent an answer Bob couldn't read.") from exc
        messages = body if isinstance(body, list) else [body]
    for message in messages:
        if isinstance(message, dict) and message.get("id") == request_id:
            return message
    raise MetaError("Meta sent no answer to the request.")


def result_text(result: dict) -> str:
    """A tool result as text: its structured content as JSON when given, else its text parts."""
    if result.get("structuredContent") is not None:
        return json.dumps(result["structuredContent"], indent=1, ensure_ascii=False)
    parts = [str(part.get("text", "")) for part in result.get("content", []) if part.get("type") == "text"]
    return "\n".join(parts)


def show(text: str, label: str) -> str:
    """Every answer is saved to the run's output folder, so it is read from the file, never copied by hand; it is
    printed in full when short, and its start when long."""
    folder = Path(os.environ.get("BOB_OUTPUT_DIR") or ".")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    path = folder / f"meta-{re.sub(r'[^a-z0-9_-]', '-', label.lower())}-{stamp}.json"
    path.write_text(text)
    if len(text) <= PRINT_LIMIT:
        return f"{text}\n\n(saved: {path})"
    return f"{text[:PRINT_LIMIT]}\n… (cut at {PRINT_LIMIT} characters; the whole answer is in {path})"


def _arguments(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError as exc:
        raise MetaError(f"--args must be JSON, e.g. '{{\"date_preset\": \"last_7d\"}}': {exc}") from exc
    if not isinstance(value, dict):
        raise MetaError("--args must be a JSON object: {\"name\": value, ...}")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="meta_ads", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("accounts")
    sub.add_parser("tools")
    call = sub.add_parser("call")
    call.add_argument("tool")
    call.add_argument("--args", default="{}")
    report = sub.add_parser("report", help="numbers for a period, prepared and checked the same way every time")
    report.add_argument("--account", default="", help="ad account id; defaults to this resource's own id")
    report.add_argument("--level", default="campaign", help="ad_account, campaign, adset or ad")
    report.add_argument("--period", default="", help="a Bob period: 'last week', 'yesterday', 'wow', 'mtd', a date")
    report.add_argument("--from", dest="start", default="", help="YYYY-MM-DD (with --to), instead of --period")
    report.add_argument("--to", dest="end", default="", help="YYYY-MM-DD")
    report.add_argument("--vs", default="", help="compare with: previous, a Bob period, or FROM..TO")
    report.add_argument("--by", default="total", help="total, day or week")
    report.add_argument("--breakdown", default="", help="publisher_platform or platform_position")
    report.add_argument("--campaign", default="", help="only these campaigns: ids, comma separated")
    report.add_argument("--args", dest="meta_args", default="{}",
                        help="any of Meta's own ads_get_ad_entities arguments as JSON; extra fields are added")
    return parser


def _report(client: MetaAds, args: argparse.Namespace) -> str:
    if __package__:
        from . import report
    else:
        import report  # run as a script from the plugin folder
    def answer(name: str, arguments: dict) -> dict:
        try:
            return client.answer(name, arguments)
        except MetaError as exc:          # the report decides what a failed call means (e.g. a check it skips)
            raise report.ReportError(str(exc)) from None

    try:
        return report.run_report(answer, args.account or os.environ.get("BOB_RESOURCE_ID", ""), args.level,
                                 period=args.period, start=args.start, end=args.end, vs=args.vs, by=args.by,
                                 breakdown=args.breakdown, campaign=args.campaign, extra=_arguments(args.meta_args),
                                 settings=report.account_settings(dict(os.environ)))
    except report.ReportError as exc:
        raise MetaError(str(exc)) from None


def _more_pages(text: str, result: dict) -> str:
    """A one-page answer that has more pages says so: `call` never follows them, `report` does."""
    body = result.get("structuredContent") if isinstance(result.get("structuredContent"), dict) else {}
    cursor = (body.get("pagination") or {}).get("next_cursor") if isinstance(body, dict) else None
    if not cursor:
        return text
    return (f"{text}\n\nMORE PAGES: this is one page of Meta's answer. For totals use `report`; to read the next "
            f"page run the same call with \"cursor\": \"{cursor}\" added to --args.")


def run(argv: list[str], transport: httpx.BaseTransport | None = None) -> tuple[int, str]:
    args = _parser().parse_args(argv)
    client = None
    try:
        if args.command == "call" and not is_read_tool(args.tool):
            raise MetaError(f"{args.tool} is not a reading tool. meta-ads is read-only: make changes in Ads Manager.")
        arguments = _arguments(args.args) if args.command == "call" else {}
        client = MetaAds(os.environ.get("META_ACCESS_TOKEN", ""), transport=transport)
        client.start()
        if args.command == "tools":
            listed = [{"name": t.get("name"), "description": t.get("description", ""),
                       "arguments": t.get("inputSchema", {})} for t in client.tools()]
            return 0, show(json.dumps(listed, indent=1, ensure_ascii=False), "tools")
        if args.command == "report":
            return 0, _report(client, args)
        result = client.call("ads_get_ad_accounts", {}) if args.command == "accounts" else client.call(args.tool, arguments)
        text = result_text(result)
        if result.get("isError"):
            return 1, f"Meta couldn't do that: {text[:2000]}"
        return 0, _more_pages(show(text, args.tool if args.command == "call" else "accounts"), result)
    except MetaError as exc:
        return 1, str(exc)
    finally:
        if client:
            client.close()


def main() -> int:
    code, text = run(sys.argv[1:])
    print(text, file=sys.stdout if code == 0 else sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
