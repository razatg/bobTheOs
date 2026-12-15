"""The door end to end: a person uses Bob from their own AI (an MCP client, as Claude or Codex is), through Bob
running on a real port. Bob's sign-in and consent, their own tools, every plugin command run on Bob and a file
brought to their computer, a page saved to the team's wiki, a change made live only after they approve it in Bob,
a problem reported to the plugin's Admin. And the doors that stay shut.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
import socket
import threading
import time
import unittest
from urllib.parse import parse_qs, urlparse

import httpx

from tests.e2e.harness import Journey, saved_wiki_path

CALLBACK = "http://127.0.0.1:1/callback"   # the app's own address for the sign-in's answer (never called here)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Door(Journey):
    """Bob on a real port with its public address set, the plugin installed and the client set up."""

    def more_environment(self) -> dict[str, str]:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        return {"BOB_PUBLIC_URL": self.url}

    def start_bob(self):
        import uvicorn
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                break
            time.sleep(0.05)
        return httpx.Client(base_url=self.url, timeout=120)

    def stop_bob(self) -> None:
        self.server.should_exit = True
        self.thread.join(20)
        self.client.close()

    def setUp(self):
        super().setUp()
        self.install_plugin()
        self.set_up_client()

    def open_door(self, enabled: bool = True) -> None:
        self._ok(self.client.put(f"/api/admin/clients/{self.client_id}/door", headers=self.admin, json={"enabled": enabled}))

    # ------------------------------------------------------------ the app signs in, as Claude or Codex does
    def connect(self, person: str, headers) -> str:
        """Register the app, send the person through Bob's consent, swap the code for a token."""
        app = self._ok(self.client.post("/register", json={
            "redirect_uris": [CALLBACK], "client_name": "Claude Code", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}), 201)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        started = self.client.get("/authorize", params={
            "response_type": "code", "client_id": app["client_id"], "redirect_uri": CALLBACK, "state": "s1",
            "code_challenge": challenge, "code_challenge_method": "S256", "scope": "bob"}, follow_redirects=False)
        self.assertEqual(started.status_code, 302, started.text)
        consent = urlparse(started.headers["location"])
        page = headers.client.get(f"{consent.path}?{consent.query}")
        self.assertIn("Claude Code", page.text)
        answer = headers.client.post("/connect/consent", data={
            "request_id": parse_qs(consent.query)["request"][0], "csrf": headers["X-CSRF-Token"],
            "client": self.client_id, "allow": "1"}, follow_redirects=False)
        self.assertEqual(answer.status_code, 303, answer.text)
        back = parse_qs(urlparse(answer.headers["location"]).query)
        self.assertEqual(back["state"], ["s1"])
        token = self._ok(self.client.post("/token", data={
            "grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": CALLBACK,
            "client_id": app["client_id"], "code_verifier": verifier}))
        return token["access_token"]

    def ai(self, token: str, script, answers: list | None = None):
        """The person's AI: an MCP session with Bob, running `script(session)`. With `answers`, their app can be
        asked questions (MCP elicitation): it shows each and answers with the next of `answers`."""
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async def run():
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=120) as http:
                async with streamable_http_client(f"{self.url}/mcp", http_client=http) as (read, write, *_):
                    async def asked(context, params):
                        import mcp_types as types
                        shown.append(params.message)
                        return types.ElicitResult(action="accept", content={"approve": answers.pop(0)})

                    shown = self.asked = []
                    callback = {"elicitation_callback": asked} if answers is not None else {}
                    async with ClientSession(read, write, **callback) as session:
                        await session.initialize()
                        return await script(session)
        return asyncio.run(run())


def _result(answer) -> dict:
    if answer.is_error:
        return {"error": " ".join(getattr(part, "text", "") for part in answer.content)}
    if answer.structured_content is not None:
        return answer.structured_content
    return json.loads(answer.content[0].text)


class UseBobFromYourOwnAI(Door):
    def test_everything_runs_on_bob_she_gets_a_file_saves_for_the_team_and_makes_live_after_approval(self):
        self.open_door()
        asha = self.login("asha")
        self.sign_in("asha", asha)
        token = self.connect("asha", asha)
        seen = {}

        async def look_and_pull(session):
            listed = {tool.name for tool in (await session.list_tools()).tools}
            seen["tools"] = listed
            seen["accounts"] = _result(await session.call_tool("bob_accounts", {}))
            seen["pull"] = _result(await session.call_tool("bob_plugin_run", {
                "plugin": "e2e-ads", "command": "report --from 2026-11-01 --to 2026-11-02"}))
            seen["files"] = _result(await session.call_tool("bob_file_get", {"plugin": "e2e-ads", "account": "Main"}))
            seen["file"] = _result(await session.call_tool("bob_file_get", {
                "plugin": "e2e-ads", "account": "Main", "path": "report_2026-11-01_2026-11-02.csv"}))
            seen["summary"] = _result(await session.call_tool("bob_plugin_run", {"plugin": "e2e-ads", "command": "summary"}))
            return seen

        self.ai(token, look_and_pull)
        # Her own tools, and the door's; nothing that only makes sense in a chat in Bob.
        self.assertLessEqual({"bob_accounts", "bob_plugin_run", "bob_make_live", "bob_memory_save"}, seen["tools"])
        self.assertNotIn("bob_schedule_create", seen["tools"])
        self.assertNotIn("bob_plugin_get", seen["tools"])                     # a plugin's code never leaves Bob
        self.assertFalse({"bob_plugin_fetch", "bob_plugin_submit"} & seen["tools"])   # Bob's own features stay in Bob
        self.assertEqual([p["plugin"] for p in seen["accounts"]["plugins"]], ["e2e-ads"])   # no scheduler, no builder
        plugin = next(p for p in seen["accounts"]["plugins"] if p["plugin"] == "e2e-ads")
        self.assertEqual(plugin["accounts"], [{"name": "Main", "permission": "read_write"}])   # not Second
        self.assertLessEqual({"report", "summary", "budget-propose", "budget-apply"}, {c["command"] for c in plugin["commands"]})
        # The pull ran on Bob, with the key and her sign-in Bob keeps; she gets the file once, by its link.
        self.assertEqual(seen["pull"].get("exit_code"), 0, seen["pull"])
        self.assertIn("report_2026-11-01_2026-11-02.csv", [f["path"] for f in seen["files"]["files"]])
        csv = httpx.get(seen["file"]["download"])
        self.assertEqual(csv.status_code, 200)
        self.assertIn("2026-11-01,11", csv.text)
        self.assertEqual(httpx.get(seen["file"]["download"]).status_code, 404)              # used once
        # The processing runs on Bob too.
        self.assertIn("1 reports: spend 23, clicks 9", seen["summary"]["output"])

        async def save_and_propose(session):
            seen["saved"] = _result(await session.call_tool("bob_memory_save", {
                "kind": "report", "title": "Main spend, first two days", "body": "Spend 23, clicks 9.",
                "period": "2026-11-01..2026-11-02"}))
            proposed = _result(await session.call_tool("bob_plugin_run", {
                "plugin": "e2e-ads", "command": "budget-propose --budget 150"}))
            seen["proposal"] = {"plan": saved_wiki_path(proposed["output"], "proposals/"),
                                "approval_hash": re.search(r"approval_hash: (\w+)", proposed["output"])[1]}
            seen["first"] = _result(await session.call_tool("bob_make_live", {
                "plugin": "e2e-ads", "command": "budget-apply", **seen["proposal"]}))
            return seen

        self.ai(token, save_and_propose)
        # It is no chat in Bob: not in her threads, and Bob doesn't open on it. An Admin sees it in Sessions.
        threads = self._ok(asha.client.get("/api/conversations"))
        self.assertNotIn("From Claude Code", [t["title"] for t in threads])
        opened = self._ok(asha.client.post("/api/threads/open", headers=asha))
        self.assertTrue(opened["created"], opened)
        sessions = self._ok(self.client.get("/api/admin/codex-sessions", headers=self.admin))
        self.assertIn("From Claude Code, through bob-growth-os", [s["user_prompt"] for s in sessions])
        # Saved for the team: in the client wiki on Bob, not on her computer.
        wiki = (self.base / "state").resolve()
        # Filed with the account the numbers came from, saying who saved it, from which app, and what ran.
        page = next(p for p in wiki.rglob("*main-spend*.md"))
        self.assertIn("/111111/reports/", page.as_posix())
        header = page.read_text()
        for part in ("saved_by: asha", "From Claude Code", "Main (e2e-ads v1)", "./bob run e2e-ads report"):
            self.assertIn(part, header)
        used = next(s for s in self._ok(self.client.get("/api/admin/codex-sessions", headers=self.admin))
                    if s["user_prompt"].startswith("From Claude Code"))["plugins_used"]
        self.assertEqual([(p["name"], p["ok"]) for p in used], [("e2e-ads", True)])
        # Nothing goes live until she approves the exact changes in Bob.
        self.assertIn("/connect/approve/", seen["first"]["error"])
        self.assertEqual(self.platform.changes, [])
        link = urlparse(re.search(r"(http\S+/connect/approve/\S+)", seen["first"]["error"])[1]).path
        self.assertIn("150", asha.client.get(link).text)
        self.assertIn("Approved", asha.client.post(link, data={"csrf": asha["X-CSRF-Token"], "approve": "1"}).text)

        async def make_live(session):
            arguments = {"plugin": "e2e-ads", "command": "budget-apply", **seen["proposal"]}
            seen["live"] = _result(await session.call_tool("bob_make_live", arguments))
            seen["again"] = _result(await session.call_tool("bob_make_live", arguments))
            return seen

        self.ai(token, make_live)
        self.assertTrue(seen["live"].get("live"), seen["live"])
        self.assertEqual([(c["account"], c["by"], c["to"]) for c in self.platform.changes], [("111111", "asha", 150.0)])
        self.assertNotIn("live", seen["again"])                       # the approval was used; never sent twice
        self.assertEqual(len(self.platform.changes), 1)


class SeveralAccounts(Door):
    def test_a_saved_page_goes_to_the_account_named_and_a_failed_run_is_no_source(self):
        self.grant(self.accounts["Second"], self.people["asha"], "read_write")
        self.open_door()
        asha = self.login("asha")
        self.sign_in("asha", asha)

        async def work_on_second(session):
            failed = _result(await session.call_tool("bob_plugin_run", {
                "plugin": "e2e-ads", "command": "report --resource Main --no-such-option"}))
            ran = _result(await session.call_tool("bob_plugin_run", {
                "plugin": "e2e-ads", "command": "report --resource 222222 --from 2026-11-01 --to 2026-11-02"}))
            await session.call_tool("bob_memory_save", {"kind": "report", "title": "Second spend", "body": "Two days."})
            return failed, ran

        failed, ran = self.ai(self.connect("asha", asha), work_on_second)
        self.assertNotEqual(failed.get("exit_code"), 0, failed)
        self.assertEqual(ran.get("exit_code"), 0, ran)
        page = next((self.base / "state").resolve().rglob("*second-spend*.md"))
        self.assertIn("/222222/reports/", page.as_posix())


class ApproveInYourOwnApp(Door):
    def test_an_app_that_can_ask_gets_the_approval_there_and_a_no_sends_nothing(self):
        self.open_door()
        asha = self.login("asha")
        self.sign_in("asha", asha)
        token = self.connect("asha", asha)

        async def propose_then_ask_twice(session):
            proposed = _result(await session.call_tool("bob_plugin_run", {
                "plugin": "e2e-ads", "command": "budget-propose --budget 175"}))
            arguments = {"plugin": "e2e-ads", "command": "budget-apply",
                         "plan": saved_wiki_path(proposed["output"], "proposals/"),
                         "approval_hash": re.search(r"approval_hash: (\w+)", proposed["output"])[1]}
            declined = _result(await session.call_tool("bob_make_live", arguments))
            approved = _result(await session.call_tool("bob_make_live", arguments))
            return declined, approved

        declined, approved = self.ai(token, propose_then_ask_twice, answers=[False, True])
        self.assertIn("100.0", self.asked[0])                                     # she sees the exact change
        self.assertIn("175", self.asked[0])
        self.assertNotIn("live", declined)
        self.assertTrue(approved.get("live"), approved)
        self.assertEqual([(c["by"], c["to"]) for c in self.platform.changes], [("asha", 175.0)])


class DoorsThatStayShut(Door):
    def test_closed_until_the_admin_opens_it_and_shut_again_when_they_close_it(self):
        asha = self.login("asha")
        app = self._ok(self.client.post("/register", json={
            "redirect_uris": [CALLBACK], "client_name": "Codex", "token_endpoint_auth_method": "none"}), 201)
        started = self.client.get("/authorize", params={
            "response_type": "code", "client_id": app["client_id"], "redirect_uri": CALLBACK, "state": "s",
            "code_challenge": "x" * 43, "code_challenge_method": "S256"}, follow_redirects=False)
        consent = urlparse(started.headers["location"])
        self.assertIn("hasn't switched on", asha.client.get(f"{consent.path}?{consent.query}").text)
        self.assertEqual(self.client.post("/mcp", json={}).status_code, 401)        # no token, no Bob
        self.open_door()
        token = self.connect("asha", asha)
        self.assertTrue(self.ai(token, lambda s: _accounts(s)))
        self.open_door(False)                                                       # closing it disconnects her
        with self.assertRaises(Exception):
            self.ai(token, lambda s: _accounts(s))

    def test_a_result_that_looks_wrong_is_reported_to_the_plugins_admin_not_worked_around(self):
        self.open_door()
        asha = self.login("asha")
        token = self.connect("asha", asha)

        async def report(session):
            return (_result(await session.call_tool("bob_report_problem", {
                        "plugin": "e2e-ads", "command": "summary", "what_looked_wrong": "0 reports for a pulled week",
                        "expected": "the week's spend"})),
                    _result(await session.call_tool("bob_report_problem", {
                        "plugin": "not-here", "what_looked_wrong": "x"})))

        filed, refused = self.ai(token, report)
        self.assertTrue(filed.get("reported"), filed)
        self.assertIn("not one you can use here", refused["error"])
        reports = self._ok(self.client.get("/api/admin/plugins/e2e-ads/reports", headers=self.admin))
        self.assertEqual([(r["person"], r["client"], r["what"]) for r in reports], [("asha", "Acme", "0 reports for a pulled week")])
        self.assertEqual(asha.client.get("/api/admin/plugins/e2e-ads/reports", headers=asha).status_code, 403)


class KeptInBob(Door):
    def test_a_plugin_the_admin_keeps_in_bob_is_neither_listed_nor_run_until_offered_again(self):
        self.open_door()
        self._ok(self.client.put(f"/api/admin/clients/{self.client_id}/packages/plugin-builder/enabled",
                                 headers=self.admin, json={"enabled": True}))
        admin_page = f"/api/admin/plugins/e2e-ads/door"
        self.assertEqual(self._ok(self.client.get(admin_page, headers=self.admin)), {"available": True, "offered": True})
        self._ok(self.client.put(admin_page, headers=self.admin, json={"enabled": False}))
        asha = self.login("asha")
        token = self.connect("asha", asha)

        async def try_it(session):
            return (_result(await session.call_tool("bob_accounts", {})),
                    _result(await session.call_tool("bob_plugin_run", {"plugin": "e2e-ads", "command": "summary"})),
                    _result(await session.call_tool("bob_report_problem", {"plugin": "e2e-ads", "what_looked_wrong": "x"})))

        accounts, ran, reported = self.ai(token, try_it)
        self.assertEqual(accounts["plugins"], [])
        self.assertIn("not offered here", ran["error"])
        self.assertIn("not one you can use here", reported["error"])
        self._ok(self.client.put(admin_page, headers=self.admin, json={"enabled": True}))
        accounts, ran, _ = self.ai(token, try_it)
        self.assertEqual([p["plugin"] for p in accounts["plugins"]], ["e2e-ads"])
        self.assertEqual(ran.get("exit_code"), 0, ran)


async def _accounts(session):
    return _result(await session.call_tool("bob_accounts", {}))


if __name__ == "__main__":
    unittest.main()
