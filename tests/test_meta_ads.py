"""The Meta Ads plugin: a read-only client for Meta's Ads MCP server, tested against a fake server (no network)."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from packages.meta_ads.tools import meta_ads


class FakeMeta:
    """Meta's MCP server as seen over HTTP: a session id after initialize, then JSON-RPC answers."""

    def __init__(self, tools=None, answers=None, status=200, stream=False):
        self.requests = []
        self.tools = tools or []
        self.answers = answers or {}
        self.status = status
        self.stream = stream

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request.headers, body))
        if self.status != 200:
            return httpx.Response(self.status, text="nope")
        if "id" not in body:
            return httpx.Response(202)
        if body["method"] == "initialize":
            result, headers = {"protocolVersion": meta_ads.PROTOCOL, "capabilities": {"tools": {}}}, {"mcp-session-id": "s-1"}
        elif body["method"] == "tools/list":
            cursor = body["params"].get("cursor")
            page = self.tools[1:] if cursor else self.tools[:1]
            result, headers = {"tools": page, **({} if cursor or len(self.tools) < 2 else {"nextCursor": "p2"})}, {}
        else:
            result, headers = self.answers[body["params"]["name"]], {}
        message = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.stream:
            return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                                  text=f"event: message\ndata: {json.dumps(message)}\n\n")
        return httpx.Response(200, headers=headers, json=message)


def run(argv, fake, token="tok-1"):
    with mock.patch.dict(os.environ, {"META_ACCESS_TOKEN": token}):
        return meta_ads.run(argv, transport=httpx.MockTransport(fake))


class MetaAdsTests(unittest.TestCase):
    def test_only_reading_tools_count_as_reading(self):
        for name in ("ads_get_ad_accounts", "ads_get_custom_audience_adsets", "ads_insights_anomaly_signal",
                     "ads_library_search", "ads_get_ad_preview"):
            self.assertTrue(meta_ads.is_read_tool(name), name)
        for name in ("ads_create_campaign", "ads_update_entity", "ads_activate_entity", "ads_delete_custom_audience",
                     "ads_boost_ig_post", "ads_get_and_update", "ads_create_ad", "something_else"):
            self.assertFalse(meta_ads.is_read_tool(name), name)

    def test_metas_own_tool_list_splits_into_reads_and_changes(self):
        # Every tool on Meta's "ad creation and management" page, as Meta names them.
        reads = ("ads_get_ad_accounts ads_get_ad_account_pages ads_get_pages_for_business ads_get_user_pages "
                 "ads_get_field_context ads_get_creatives ads_get_creative_ads ads_get_ad_images ads_get_ad_videos "
                 "ads_get_ad_preview ads_get_ad_entities ads_library_search ads_get_ig_accounts ads_get_ig_media "
                 "ads_get_ad_account_custom_audiences ads_get_custom_audience ads_get_custom_audience_adsets").split()
        changes = ("ads_create_campaign ads_create_ad_set ads_create_ad ads_update_entity ads_activate_entity "
                   "ads_create_creative ads_boost_ig_post ads_create_custom_audience ads_update_custom_audience "
                   "ads_update_custom_audience_users ads_delete_custom_audience").split()
        self.assertEqual([n for n in reads if not meta_ads.is_read_tool(n)], [])
        self.assertEqual([n for n in changes if meta_ads.is_read_tool(n)], [])

    def test_accounts_opens_a_session_and_sends_the_token_only_to_meta(self):
        fake = FakeMeta(answers={"ads_get_ad_accounts": {"content": [{"type": "text", "text": "act_1 Rides"}]}})
        code, text = run(["accounts"], fake)
        self.assertEqual((code, text), (0, "act_1 Rides"))
        methods = [body.get("method") for _, body in fake.requests]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/call"])
        self.assertTrue(all(h["authorization"] == "Bearer tok-1" for h, _ in fake.requests))
        self.assertEqual(fake.requests[-1][0]["mcp-session-id"], "s-1")

    def test_answers_in_an_event_stream_and_structured_results(self):
        fake = FakeMeta(stream=True, answers={"ads_get_ad_entities": {"structuredContent": {"spend": 12.5}}})
        code, text = run(["call", "ads_get_ad_entities", "--args", '{"level": "campaign"}'], fake)
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(text), {"spend": 12.5})
        self.assertEqual(fake.requests[-1][1]["params"], {"name": "ads_get_ad_entities", "arguments": {"level": "campaign"}})

    def test_a_change_is_refused_before_anything_reaches_meta(self):
        fake = FakeMeta()
        code, text = run(["call", "ads_update_entity", "--args", '{"status": "PAUSED"}'], fake)
        self.assertEqual(code, 1)
        self.assertIn("read-only", text)
        self.assertEqual(fake.requests, [])

    def test_tools_lists_only_reading_tools_across_pages(self):
        fake = FakeMeta(tools=[{"name": "ads_get_ad_accounts", "description": "Accounts", "inputSchema": {}},
                               {"name": "ads_create_campaign", "description": "Create"},
                               {"name": "ads_insights_performance_trend", "description": "Trend"}])
        code, text = run(["tools"], fake)
        self.assertEqual(code, 0, text)
        self.assertEqual([t["name"] for t in json.loads(text)], ["ads_get_ad_accounts", "ads_insights_performance_trend"])

    def test_token_problems_say_what_the_admin_does(self):
        code, text = run(["accounts"], FakeMeta(status=401))
        self.assertEqual(code, 1)
        self.assertIn("CONNECTION", text)
        code, text = run(["accounts"], FakeMeta(), token="")
        self.assertEqual(code, 1)
        self.assertIn("not connected", text)
        code, text = run(["accounts"], FakeMeta(status=429))
        self.assertIn("rate limit", text)

    def test_meta_errors_and_bad_arguments_are_explained(self):
        fake = FakeMeta(answers={"ads_get_ad_entities": {"isError": True, "content": [{"type": "text", "text": "Unknown field"}]}})
        self.assertEqual(run(["call", "ads_get_ad_entities"], fake), (1, "Meta couldn't do that: Unknown field"))
        code, text = run(["call", "ads_get_ad_entities", "--args", "not json"], FakeMeta())
        self.assertEqual(code, 1)
        self.assertIn("--args must be JSON", text)

    def test_a_long_answer_is_saved_to_the_output_folder(self):
        long = "x" * (meta_ads.PRINT_LIMIT + 10)
        fake = FakeMeta(answers={"ads_get_ad_entities": {"content": [{"type": "text", "text": long}]}})
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"BOB_OUTPUT_DIR": folder}):
            code, text = run(["call", "ads_get_ad_entities"], fake)
            saved = list(Path(folder).glob("meta-ads_get_ad_entities-*.json"))
            self.assertEqual(code, 0)
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].read_text(), long)
            self.assertIn(str(saved[0]), text)


if __name__ == "__main__":
    unittest.main()
