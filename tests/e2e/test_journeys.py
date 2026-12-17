"""Bob's end-to-end journeys: what people do, through Bob's real paths, with the e2e plugin (tests/e2e/plugin)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tests.e2e.harness import PASSWORD, Journey, Person, plugin_files, saved_proposal


class AskAndAnswer(Journey):
    def test_an_admin_installs_a_plugin_and_a_signed_in_person_gets_an_answer_from_their_account(self):
        published = self.install_plugin()
        self.assertEqual(published["status"], "live")
        accounts = self.set_up_client()
        asha = self.login("asha")
        self.sign_in("asha", asha)
        chat = self.conversation(asha, accounts["Main"])

        async def agent(turn):
            ran = await turn.tool("bob_plugin_run", plugin="e2e-ads", command="report --from 2026-11-01 --to 2026-11-07")
            self.assertEqual(ran.get("exit_code"), 0, ran)
            return "Here is your spend.\n\n" + ran["output"]

        answer = self.say(asha, chat, "What did Main spend in the first week of November?", agent)
        self.assertEqual(answer["job"]["status"], "completed", answer)
        self.assertIn("spend 98, clicks 49", answer["reply"])              # 11..17 and 4..10 over seven days
        # What reached the platform: Asha's own sign-in, the client's key, only the account she asked about.
        reports = [r for r in self.platform.requests if r["path"].endswith("/report")]
        self.assertEqual(reports, [{"path": "/accounts/111111/report", "person": "asha",
                                    "partner_key": "partner-key-for-tests"}])
        # The agent was told about the plugin and its commands.
        self.assertIn("e2e-ads", self.agent.prompts[-1] + Path(answer["turn"].workspace, "AGENTS.md").read_text())

    def test_the_record_of_what_ran_credits_the_installed_plugin_however_the_agent_ran_it(self):
        self.install_plugin()
        accounts = self.set_up_client()
        asha = self.login("asha")
        self.sign_in("asha", asha)

        async def by_tool(turn):
            return (await turn.tool("bob_plugin_run", plugin="e2e-ads", command="report --from 2026-11-01 --to 2026-11-02"))["output"]

        async def by_shell(turn):     # ./bob <command>: the plugin here that declares it; refused, it needs its key
            code, output = await turn.shell("report", "--from", "2026-11-01", "--to", "2026-11-02")
            self.assertIn("bob_plugin_run", output)
            return "I could not get that."

        jobs = [self.say(asha, self.conversation(asha, accounts["Main"]), "Spend?", script)["job"]["id"]
                for script in (by_tool, by_shell)]
        listed = {job["job_id"]: job["plugins_used"] for job in self._ok(self.client.get("/api/admin/codex-sessions"))}
        self.assertEqual(listed[jobs[0]], [{"name": "e2e-ads", "label": "e2e-ads", "ok": True}])
        self.assertEqual(listed[jobs[1]], [{"name": "e2e-ads", "label": "e2e-ads", "ok": False}])



class WithProposals(Journey):
    """The plugin installed and the client set up; a person can propose a budget change and make it live."""

    def setUp(self):
        super().setUp()
        self.install_plugin()
        self.set_up_client()

    def propose(self, person: str, budget: int):
        """The person asks for a budget change; the agent proposes it and shows it."""
        headers = self.login(person)
        self.sign_in(person, headers)
        chat = self.conversation(headers, self.accounts["Main"])
        found = {}

        async def agent(turn):
            ran = await turn.tool("bob_plugin_run", plugin="e2e-ads", command=f"budget-propose --budget {budget}")
            self.assertEqual(ran.get("exit_code"), 0, ran)
            found.update(saved_proposal(ran["output"]))
            return ran["output"].split("It is a proposal")[0] + "Shall I make it live?"

        shown = self.say(headers, chat, f"Raise Main's daily budget to {budget}", agent)
        self.assertIn(f"100.0 -> {float(budget)}", shown["reply"])
        return headers, chat, found

    def make_live(self, headers, chat, found, approval_hash=None):
        result = {}

        async def agent(turn):
            result.update(await turn.tool("bob_make_live", plugin="e2e-ads", command="budget-apply",
                                          plan=found["plan"], approval_hash=approval_hash or found["approval_hash"]))
            return json.dumps(result)

        self.say(headers, chat, "Yes, make it live", agent)
        return result


class ProposeApproveMakeLive(WithProposals):
    def test_a_person_with_read_and_write_approves_and_the_change_goes_live_once(self):
        headers, chat, found = self.propose("asha", 150)
        self.assertEqual(self.platform.accounts["111111"].budget, 100.0)        # proposing changes nothing
        done = self.make_live(headers, chat, found)
        self.assertTrue(done.get("live"), done)
        self.assertEqual(self.platform.accounts["111111"].budget, 150.0)
        self.assertEqual([(c["account"], c["by"], c["to"]) for c in self.platform.changes], [("111111", "asha", 150.0)])
        plan = json.loads(Path(done["plan"]).read_text())                       # the receipt is on the proposal
        self.assertEqual((plan["applied"], plan["apply_results"][0]["status"]), (True, "applied"))
        again = self.make_live(headers, chat, found)                            # never sent twice
        self.assertIn("already live", again.get("error", ""))
        self.assertEqual(len(self.platform.changes), 1)
        # The ledger records it by type, from what ran, and everyone who may open Main sees it.
        kinds = lambda person: {post["kind"] for post in person.client.get("/api/ledger", headers=person).json()}
        self.assertLessEqual({"proposal", "receipt"}, kinds(headers))
        self.assertLessEqual({"proposal", "receipt"}, kinds(self.login("ravi")))

    def test_nothing_goes_live_without_the_exact_approval_or_with_read_access(self):
        headers, chat, found = self.propose("asha", 150)
        changed = self.make_live(headers, chat, found, approval_hash="0" * 64)
        self.assertIn("not the proposal the user approved", changed.get("error", ""))
        # Asha's access is lowered to READ after she saw the proposal: checked at the moment it would go live.
        self.grant(self.accounts["Main"], self.people["asha"], "read")
        refused = self.make_live(self.login("asha"), chat, found)
        self.assertIn("READ & WRITE", refused.get("error", ""))
        # Ravi has READ: he can ask for a proposal, not make it live.
        ravi, ravi_chat, ravi_found = self.propose("ravi", 120)
        self.assertIn("READ & WRITE", self.make_live(ravi, ravi_chat, ravi_found).get("error", ""))
        self.assertEqual((self.platform.accounts["111111"].budget, self.platform.changes), (100.0, []))

    def test_an_apply_command_runs_only_through_make_live(self):
        headers = self.login("asha")
        self.sign_in("asha", headers)
        chat = self.conversation(headers, self.accounts["Main"])
        seen = {}

        async def agent(turn):
            seen["tool"] = await turn.tool("bob_plugin_run", plugin="e2e-ads", command="budget-apply")
            seen["code"] = await turn.tool("bob_plugin_run", plugin="e2e-ads", command="python run.py budget-apply")
            seen["shell"] = await turn.shell("run", "e2e-ads", "budget-apply")
            return "refused"

        self.say(headers, chat, "Apply it", agent)
        for way in ("tool", "code"):
            self.assertIn("bob_make_live", json.dumps(seen[way]), seen[way])
        self.assertNotEqual(seen["shell"][0], 0)
        self.assertEqual(self.platform.changes, [])


class SignInAndAccess(Journey):
    def setUp(self):
        super().setUp()
        self.install_plugin()
        self.set_up_client()

    def report(self, headers, chat, resource=""):
        found = {}

        async def agent(turn):
            found.update(await turn.tool("bob_plugin_run", plugin="e2e-ads",
                                         command="report --from 2026-11-01 --to 2026-11-02" + resource))
            return found.get("output") if found.get("exit_code") == 0 else "I could not get that."

        return self.say(headers, chat, "Spend for the first two days?", agent), found

    def test_without_a_sign_in_or_once_it_expires_bob_asks_the_person_to_sign_in(self):
        asha = self.login("asha")
        chat = self.conversation(asha, self.accounts["Main"])
        answer, ran = self.report(asha, chat)
        self.assertNotEqual(ran.get("exit_code"), 0)
        self.assertIn("You need to sign in", answer["reply"])            # Bob's own reply, whatever the agent said
        self.assertIn("e2e-ads (sign in)", answer["reply"])
        self.sign_in("asha", asha)
        answer, ran = self.report(asha, chat)
        self.assertEqual(ran.get("exit_code"), 0, ran)
        self.platform.revoke("asha")                       # the platform ends her sign-in
        answer, ran = self.report(asha, chat)
        self.assertNotEqual(ran.get("exit_code"), 0)
        self.assertIn("You need to sign in", answer["reply"])
        self.assertIn("e2e-ads (sign in again)", answer["reply"])

    def test_a_person_reaches_only_the_accounts_they_were_given(self):
        ravi = self.login("ravi")
        self.sign_in("ravi", ravi)
        chat = self.conversation(ravi, self.accounts["Main"])
        answer, ran = self.report(ravi, chat, " --resource Second")
        self.assertNotEqual(ran.get("exit_code"), 0, ran)
        self.assertFalse([r for r in self.platform.requests if "222222" in r["path"]])
        self.assertEqual(ravi.client.post(f"/api/conversations/{chat}/account", headers=ravi,
                                          json={"account_id": self.accounts["Second"]}).status_code, 404)
        self.grant(self.accounts["Second"], self.people["ravi"], "read")          # the Admin gives him Second
        ravi = self.login("ravi")
        chat = self.conversation(ravi, self.accounts["Second"])
        answer, ran = self.report(ravi, chat)
        self.assertEqual(ran.get("exit_code"), 0, ran)
        self.assertEqual([r["path"] for r in self.platform.requests if r["path"].endswith("/report")],
                         ["/accounts/222222/report"])



class MemoryAndRestart(WithProposals):
    def test_what_a_run_saves_is_kept_for_the_account_and_seen_in_later_conversations(self):
        asha = self.login("asha")
        self.sign_in("asha", asha)

        async def report(turn):
            ran = await turn.tool("bob_plugin_run", plugin="e2e-ads", command="report --from 2026-11-01 --to 2026-11-07")
            return ran["output"]

        self.say(asha, self.conversation(asha, self.accounts["Main"]), "Spend in week one?", report)
        pages = [page["path"] for page in asha.client.get("/api/wiki", headers=asha).json()]
        page = next(path for path in pages if path.endswith("spend-2026-11-01-to-2026-11-07.md"))
        self.assertIn("Spend 98, clicks 49", asha.client.get(f"/api/wiki/{page}", headers=asha).json()["content"])
        seen = {}

        async def look(turn):        # a later conversation: the agent finds the page by searching
            found = (await turn.tool("bob_search", query="clicks spend"))["found"]
            seen["files"] = [item["path"].removeprefix("wiki/") for item in found]
            seen["page"] = await turn.tool("bob_search", page=found[0]["path"])
            return "ok"

        self.say(asha, self.conversation(asha, self.accounts["Main"]), "What do we know already?", look)
        self.assertEqual(seen["files"], [page])
        self.assertIn("Spend 98, clicks 49", seen["page"]["content"])
        ravi = self.login("ravi")                                  # Ravi reads Main: he sees it too
        self.assertIn(page, [p["path"] for p in ravi.client.get("/api/wiki", headers=ravi).json()])

    def test_a_proposal_is_recorded_and_can_be_made_live_after_bob_restarts(self):
        headers, chat, found = self.propose("asha", 175)
        posts = headers.client.get("/api/ledger", headers=headers).json()
        self.assertTrue(any(post.get("kind") == "proposal" for post in posts), posts)
        self.client.__exit__(None, None, None)                    # Bob restarts
        from fastapi.testclient import TestClient
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.app.state.runner = self.agent
        done = self.make_live(self.login("asha"), chat, found)
        self.assertTrue(done.get("live"), done)
        self.assertEqual(self.platform.accounts["111111"].budget, 175.0)

    def test_a_later_chat_finds_a_proposal_makes_it_live_and_its_page_says_so(self):
        headers, _, proposed = self.propose("asha", 160)
        chat, seen = self.conversation(headers, self.accounts["Main"]), {}

        async def look(turn):
            seen["before"] = (await turn.tool("bob_search", query="budget", kind="proposal"))["found"][0]
            return "It is not live yet."

        self.say(headers, chat, "Did we ever raise Main's budget?", look)
        self.assertEqual({name: seen["before"][key] for name, key in (("plan", "proposal"), ("approval_hash",) * 2)}, proposed)
        self.assertEqual(seen["before"]["status"], "not live")
        self.assertTrue(self.make_live(headers, chat, proposed).get("live"))

        async def again(turn):
            seen["page"] = await turn.tool("bob_search", page=seen["before"]["path"])
            return "Live."

        self.say(headers, chat, "And now?", again)
        self.assertEqual(seen["page"]["status"], "live")
        self.assertIn("## Made live", seen["page"]["content"])

    def test_the_shell_command_and_help_work_with_no_internet(self):
        asha, seen = self.login("asha"), {}

        async def agent(turn):
            seen["help"] = await turn.tool("bob_plugin_run", plugin="e2e-ads", command="help budget-propose")
            seen["ledger"] = await turn.shell("ledger", "--days", "1")
            return "ok"

        self.say(asha, self.conversation(asha, self.accounts["Main"]), "What can you do?", agent)
        self.assertIn("--budget` number (required)", seen["help"]["output"])
        self.assertIn('"posts"', str(seen["ledger"]))



class AddAPluginByLink(Journey):
    def test_a_person_adds_a_plugin_from_a_github_link_and_bob_downloads_it_not_the_agent(self):
        # The Admin lets Asha build plugins (Plugin Builder is handed out person by person).
        base = f"/api/admin/clients/{self.client_id}"
        self._ok(self.client.post(f"{base}/users", headers=self.admin, json={"identifier": "asha", "password": PASSWORD}))
        asha_id = self.app.state.store.one("SELECT id FROM users WHERE email_or_identifier='asha'")["id"]
        self.app.state.store.run("UPDATE users SET password_must_change=0 WHERE id=?", (asha_id,))
        self._ok(self.client.put(f"{base}/packages/plugin-builder/enabled", headers=self.admin, json={"enabled": True}))
        self._ok(self.client.put(f"{base}/packages/plugin-builder/users/{asha_id}", headers=self.admin,
                                 json={"allowed": True}))
        # The plugin's author released it on GitHub as a folder of a shared repository, tagged e2e-ads/v1.
        sha = self.platform.publish("acme/bob-plugins", "e2e-ads/v1", "e2e-ads",
                                    plugin_files(self.platform_url, self.platform.secure_url))
        self.agent.outside["BOB_GITHUB_URL"] = self.platform_url
        asha = self.login("asha")
        seen = {}

        async def add(turn):
            self.assertIn("bob_plugin_fetch", turn.tools)
            fetched = await turn.tool("bob_plugin_fetch", link="https://github.com/acme/bob-plugins/tree/e2e-ads/v1/e2e-ads")
            seen["fetched"] = fetched
            seen["files"] = sorted(p.name for p in (turn.workspace / fetched["path"]).iterdir())
            seen["submitted"] = await turn.tool("bob_plugin_submit", folder=fetched["path"], source=fetched["source"],
                                                review="**What it does:** budgets and spend for e2e test accounts.")
            return "Submitted for your Admin."

        self.say(asha, self.conversation(asha), "Add https://github.com/acme/bob-plugins/tree/e2e-ads/v1/e2e-ads as a plugin", add)
        self.assertEqual(seen["fetched"]["source"], f"https://github.com/acme/bob-plugins@{sha}:e2e-ads", seen)
        self.assertIn("package.yaml", seen["files"])
        self.assertTrue(seen["submitted"].get("submitted"), seen["submitted"])
        # The Admin sees exactly where it came from: that repository, that commit, that folder.
        listed = self._ok(self.client.get("/api/admin/packages", headers=self.admin))
        mine = [p for p in (listed if isinstance(listed, list) else listed.get("packages", [])) if p.get("name") == "e2e-ads"]
        self.assertTrue(mine and mine[0].get("source") == seen["fetched"]["source"], mine)

    def test_a_link_that_is_not_a_plugin_is_refused_before_anything_is_written(self):
        self._ok(self.client.put(f"/api/admin/clients/{self.client_id}/packages/plugin-builder/enabled",
                                 headers=self.admin, json={"enabled": True}))      # Admins may always build plugins
        self.platform.publish("acme/notes", "v1", "docs", {"README.md": b"# just notes"})
        self.agent.outside["BOB_GITHUB_URL"] = self.platform_url
        seen = {}

        async def add(turn):
            seen["result"] = await turn.tool("bob_plugin_fetch", link="https://github.com/acme/notes/tree/v1/docs")
            seen["written"] = (turn.workspace / "plugins" / "docs").exists()
            return "That is not a plugin."

        admin = Person(self.admin, client=self.client)
        self.say(admin, self.conversation(admin), "Add https://github.com/acme/notes/tree/v1/docs", add)
        self.assertIn("not a Bob plugin", seen["result"].get("error", ""))
        self.assertFalse(seen["written"])


if __name__ == "__main__":
    unittest.main()
