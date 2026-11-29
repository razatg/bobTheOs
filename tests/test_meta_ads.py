"""The Meta Ads plugin: a read-only client for Meta's Ads MCP server, tested against a fake server (no network)."""
import csv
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
            if callable(result):
                result = result(body["params"]["arguments"])
        message = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.stream:
            return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                                  text=f"event: message\ndata: {json.dumps(message)}\n\n")
        return httpx.Response(200, headers=headers, json=message)


OUTPUT = tempfile.mkdtemp(prefix="meta-ads-test-")   # answers are always saved; never into the repo


def run(argv, fake, token="tok-1"):
    env = {"META_ACCESS_TOKEN": token, "BOB_OUTPUT_DIR": os.environ.get("BOB_OUTPUT_DIR") or OUTPUT}
    with mock.patch.dict(os.environ, env):
        return meta_ads.run(argv, transport=httpx.MockTransport(fake))


def answer_of(text):
    """What Meta answered, without the line saying where it was saved."""
    return text.split("\n\n(saved: ")[0]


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
        self.assertEqual((code, answer_of(text)), (0, "act_1 Rides"))
        saved = Path(text.split("(saved: ")[1].rstrip(")"))
        self.assertEqual(saved.read_text(), "act_1 Rides")                       # every answer is also a file
        methods = [body.get("method") for _, body in fake.requests]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/call"])
        self.assertTrue(all(h["authorization"] == "Bearer tok-1" for h, _ in fake.requests))
        self.assertEqual(fake.requests[-1][0]["mcp-session-id"], "s-1")

    def test_answers_in_an_event_stream_and_structured_results(self):
        fake = FakeMeta(stream=True, answers={"ads_get_ad_entities": {"structuredContent": {"spend": 12.5}}})
        code, text = run(["call", "ads_get_ad_entities", "--args", '{"level": "campaign"}'], fake)
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(answer_of(text)), {"spend": 12.5})
        params = fake.requests[-1][1]["params"]
        self.assertEqual(params["name"], "ads_get_ad_entities")
        self.assertEqual(params["arguments"]["level"], "campaign")
        self.assertEqual(len(params["arguments"]["client_conversation_id"]), 20)   # Meta asks for one on every call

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
        self.assertEqual([t["name"] for t in json.loads(answer_of(text))],
                         ["ads_get_ad_accounts", "ads_insights_performance_trend"])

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

    def test_a_refusal_carries_metas_own_reason(self):
        class Refusing(FakeMeta):
            def __call__(self, request):
                return httpx.Response(401, json={"title": "This resource is restricted to certain users"})
        code, text = run(["accounts"], Refusing())
        self.assertEqual(code, 1)
        self.assertIn("restricted to certain users", text)
        self.assertIn("CONNECTION", text)

    def test_one_page_of_a_longer_answer_says_there_are_more(self):
        page = {"structuredContent": {"ad_entities": "[]", "pagination": {"next_cursor": "c2"}}}
        code, text = run(["call", "ads_get_ad_entities"], FakeMeta(answers={"ads_get_ad_entities": page}))
        self.assertEqual(code, 0)
        self.assertIn("MORE PAGES", text)
        self.assertIn('"cursor": "c2"', text)


def money(value):
    return {"value": str(value), "unit": "INR"}


def meta_row(id_, name, spend, impressions, clicks, installs, purchases=0, **extra):
    return {"id": id_, "name": name, "amount_spent": money(spend), "impressions": str(impressions),
            "clicks": str(clicks), "mobile_app_install": str(installs),
            "app_custom_event_fb_mobile_purchase": str(purchases) if purchases else None,
            "omni_complete_registration": None, "omni_add_to_cart": None, "omni_purchase_values": None,
            "reach": str(impressions // 2), "frequency": "2", **extra}


class Entities:
    """ads_get_ad_entities by period: entity rows in pages of two, and the account's own total."""

    def __init__(self, periods, account_total=None):
        self.periods, self.account_total, self.seen = periods, account_total, []

    def __call__(self, arguments):
        self.seen.append(arguments)
        since = json.loads(arguments["time_range"])["since"]
        rows = self.periods[since]
        if arguments["level"] == "ad_account":
            total = (self.account_total or {}).get(since) or self._total(rows)
            return {"structuredContent": {"ad_entities": json.dumps([total])}}
        start = int(arguments.get("cursor") or 0)
        page = {"ad_entities": json.dumps(rows[start:start + 2])}
        if start + 2 < len(rows):
            page["pagination"] = {"next_cursor": str(start + 2)}
        return {"structuredContent": page}

    @staticmethod
    def _total(rows):
        def add(field):
            return sum(float(r[field]["value"] if isinstance(r.get(field), dict) else (r.get(field) or 0))
                       for r in rows)
        return meta_row("act", "Account", add("amount_spent"), int(add("impressions")), int(add("clicks")),
                        int(add("mobile_app_install")), int(add("app_custom_event_fb_mobile_purchase")))


NOW = [meta_row("c1", "Pune", 600, 30000, 300, 30, 3), meta_row("c2", "Indore", 300, 20000, 100, 10),
       {"date_start": "2026-11-16", "amount_spent": money(0), "impressions": "0", "reach": "0"},   # Meta's filler
       meta_row("c3", "Surat", 100, 10000, 50, 5, 1)]
BEFORE = [meta_row("c1", "Pune", 400, 25000, 250, 25, 2), meta_row("c2", "Indore", 300, 15000, 100, 12)]


class MetaReportTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"BOB_OUTPUT_DIR": self.folder.name, "BOB_TODAY": "2026-12-15"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.folder.cleanup()

    def report(self, entities, *extra):
        fake = FakeMeta(answers={"ads_get_ad_entities": entities})
        return run(["report", "--account", "act_123", "--level", "campaign", *extra], fake)

    def test_a_report_reads_every_page_unpacks_numbers_and_checks_the_total(self):
        entities = Entities({"2026-11-16": NOW})
        code, text = self.report(entities, "--from", "2026-11-16", "--to", "2026-11-22")
        self.assertEqual(code, 0, text)
        pages = [a for a in entities.seen if a["level"] == "campaign"]
        self.assertEqual([a.get("cursor") for a in pages], [None, "2"])                 # every page, same request
        self.assertEqual(pages[0]["ad_account_id"], "123")
        self.assertEqual(pages[0]["time_increment"], "all_days")
        self.assertIn("amount_spent", pages[0]["fields"])
        self.assertIn("Checks: the rows add up to Meta's own total", text)
        rows = list(csv.DictReader(open(next(Path(self.folder.name).glob("meta-report-campaign-total-*.csv")))))
        self.assertEqual([r["name"] for r in rows], ["Pune", "Indore", "Surat"])        # filler row dropped
        self.assertEqual((rows[0]["amount_spent"], rows[0]["currency"]), ("600", "INR"))
        self.assertEqual(rows[0]["cost_per_install"], "20")
        self.assertIn("| cost_per_install | 22.2222 |", text)                         # 1000 / 45, from totals

    def test_rows_that_disagree_with_metas_total_are_reported(self):
        wrong = Entities({"2026-11-16": NOW}, account_total={"2026-11-16": meta_row("act", "A", 5000, 60000, 450, 45)})
        code, text = self.report(wrong, "--from", "2026-11-16", "--to", "2026-11-22")
        self.assertEqual(code, 0)
        self.assertIn("CHECK FAILED", text)
        self.assertIn("amount_spent: rows add up to 1000, Meta's total is 5000", text)

    def test_a_comparison_explains_the_change_and_who_drove_it(self):
        entities = Entities({"2026-11-16": NOW, "2026-11-09": BEFORE})
        code, text = self.report(entities, "--from", "2026-11-16", "--to", "2026-11-22", "--vs", "previous")
        self.assertEqual(code, 0, text)
        self.assertIn("| amount_spent | 1000 | 700 | +42.9% |", text)
        # spend 700 → 1000: impressions 40k → 60k at the old CPM (17.5) is +350; the CPM fall is −50
        self.assertIn("volume (impressions at the old CPM) +350.00, price (the CPM change) -50.00", text)
        self.assertIn("Moved amount_spent most: Pune +200.00 (67% of all movement)", text)
        self.assertIn("Surat +100.00 (33% of all movement)", text)                     # new this week
        self.assertTrue(list(Path(self.folder.name).glob("meta-compare-campaign-2026-11-16_2026-11-22-vs-2026-11-09_*.csv")))

    def test_periods_use_bobs_own_date_words(self):
        entities = Entities({"2026-12-07": NOW, "2026-11-30": BEFORE})
        code, text = self.report(entities, "--period", "last week", "--vs", "previous")
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(entities.seen[0]["time_range"]), {"since": "2026-12-07", "until": "2026-12-13"})
        self.assertIn("conversions may still rise", text)                              # ends 2 days before today
        code, text = self.report(entities, "--period", "someday")
        self.assertEqual(code, 1)
        self.assertIn("unknown period name", text)

    def test_a_report_cut_off_at_the_page_limit_says_so(self):
        many = Entities({"2026-11-16": NOW * 5})
        with mock.patch("packages.meta_ads.tools.report.MAX_PAGES", 2):
            code, text = self.report(many, "--from", "2026-11-16", "--to", "2026-11-22")
        self.assertEqual(code, 0)
        self.assertIn("INCOMPLETE", text)

    def test_the_accounts_settings_shape_metas_request_and_results_come_back_per_window(self):
        def adsets(arguments):
            self.seen.append(arguments)
            if arguments["level"] != "adset":
                return {"structuredContent": {"ad_entities": json.dumps([meta_row("c", "All", 300, 30000, 300, 30)])}}
            installs = {"indicator": "actions:mobile_app_install", "values": [
                {"attribution_windows": ["default"], "value": "30"}, {"attribution_windows": ["1d_click"], "value": "8"}]}
            purchases = {"indicator": "actions:app_custom_event.fb_mobile_purchase", "values": [
                {"attribution_windows": ["default"], "value": "2"}, {"attribution_windows": ["1d_click"], "value": "1"}]}
            return {"structuredContent": {"ad_entities": json.dumps([
                meta_row("a1", "Pune installs", 200, 20000, 200, 20, results=installs, attribution_setting="1d_view_1d_click"),
                meta_row("a2", "Pune purchases", 100, 10000, 100, 10, results=purchases, attribution_setting="1d_view_1d_click")])}}

        self.seen = []
        fake = FakeMeta(answers={"ads_get_ad_entities": adsets})
        env = {"BOB_RESOURCE_ID": "777", "BOB_SETTINGS": json.dumps({"attribution_window": "1d_click"})}
        with mock.patch.dict(os.environ, env):
            code, text = run(["report", "--level", "adset", "--from", "2026-12-13", "--to", "2026-12-14",
                              "--args", json.dumps({"fields": ["ctr"], "sort": "amount_spent_descending"})], fake)
        self.assertEqual(code, 0, text)
        sent = self.seen[0]
        self.assertEqual(sent["ad_account_id"], "777")                                   # the resource's own id
        self.assertEqual(sent["action_attribution_windows"], ["default", "1d_click"])    # from the setting
        self.assertIn("ctr", sent["fields"])                                             # added to the defaults
        self.assertIn("amount_spent", sent["fields"])
        self.assertEqual(sent["sort"], "amount_spent_descending")                       # any of Meta's arguments
        self.assertIn("results_<window> columns use the windows asked: default, 1d_click", text)
        self.assertIn("| mobile_app_install | 200 | 30 | 6.6667 | 8 | 25 |", text)       # one row per event, never mixed
        self.assertIn("| app_custom_event.fb_mobile_purchase | 100 | 2 | 50 | 1 | 100 |", text)
        self.assertIn("ends within 1 day of today (the attribution window)", text)
        rows = list(csv.DictReader(open(next(Path(self.folder.name).glob("meta-report-adset-total-*.csv")))))
        self.assertEqual((rows[0]["results_1d_click"], rows[0]["results_indicator"]), ("8", "actions:mobile_app_install"))

    def test_without_settings_the_plugins_own_default_window_is_used(self):
        entities = Entities({"2026-11-16": NOW})
        self.report(entities, "--from", "2026-11-16", "--to", "2026-11-22")
        self.assertEqual(entities.seen[0]["action_attribution_windows"], ["default", "7d_click"])

    def test_a_total_meta_wont_give_is_said_not_hidden(self):
        def failing_total(arguments):
            if arguments["level"] == "campaign":
                return {"isError": True, "content": [{"type": "text", "text": "Unsupported filter"}]}
            return {"structuredContent": {"ad_entities": json.dumps([meta_row("a1", "Pune", 10, 100, 1, 1)])}}
        code, text = run(["report", "--account", "1", "--level", "adset", "--from", "2026-11-16", "--to", "2026-11-22",
                          "--campaign", "11,12"], FakeMeta(answers={"ads_get_ad_entities": failing_total}))
        self.assertEqual(code, 0, text)
        self.assertIn("couldn't check the rows against Meta's own total", text)
        self.assertNotIn("Checks: the rows add up", text)

    def test_several_campaigns_are_one_scope_checked_against_their_own_total(self):
        entities = Entities({"2026-11-16": NOW})
        code, text = self.report(entities, "--from", "2026-11-16", "--to", "2026-11-22", "--campaign", "c1, c2,c3")
        self.assertEqual(code, 0, text)
        self.assertEqual(entities.seen[0]["object_ids"], ["c1", "c2", "c3"])

    def test_platform_split_and_bad_options(self):
        rows = [meta_row("c1", "Pune", 400, 20000, 200, 20, publisher_platform="facebook"),
                meta_row("c1", "Pune", 200, 10000, 100, 10, publisher_platform="instagram")]
        entities = Entities({"2026-11-16": rows})
        code, text = self.report(entities, "--from", "2026-11-16", "--to", "2026-11-22", "--breakdown", "publisher_platform")
        self.assertEqual(code, 0, text)
        self.assertEqual(entities.seen[0]["breakdowns"], ["publisher_platform"])
        self.assertIn("Pune · facebook", text)
        fake = FakeMeta()
        code, text = run(["report", "--account", "1", "--breakdown", "age", "--period", "yesterday"], fake)
        self.assertEqual(code, 1)
        self.assertIn("--breakdown must be one of", text)
        code, text = run(["report", "--period", "yesterday"], fake)
        self.assertIn("give --account", text)


if __name__ == "__main__":
    unittest.main()
