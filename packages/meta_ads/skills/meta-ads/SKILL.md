---
name: meta-ads
description: "Use for questions about Meta (Facebook and Instagram) ads: which ad accounts Bob can see, campaign, ad set and ad performance (spend, impressions, clicks, CTR, CPM, CPA, ROAS, results) by date range and breakdown, trends, anomalies, benchmarks, opportunity score, creatives, previews and audiences. Read-only."
---

# Meta Ads

Reads Meta's own Ads MCP server (`mcp.facebook.com/ads`) with the client's system-user token. Run every
command with the `bob_plugin_run` tool, plugin `meta-ads`.

## Commands

| Command | What it does |
|---|---|
| `accounts` | The ad accounts this client's token can see (start here when the account isn't known). |
| `tools` | The reading tools available, each with its description and the arguments it takes. |
| `call <tool> --args '<json>'` | Runs one reading tool, e.g. `call ads_get_ad_entities --args '{...}'` with the arguments `tools` lists. |

Meta changes tool arguments over time, so before the first `call` of a tool in a chat, run `tools` and use
the argument names it lists. Don't guess them.

## Method

1. **Account:** if the person didn't name one, run `accounts`. One account: use it. Several: ask which, by name.
2. **Period:** take the dates the person gives. "Last week" means the last full Monday–Sunday; say the dates
   you used. Compare like with like (same length, same weekdays).
3. **Numbers:** get them from a tool, never estimate. State the currency and the attribution setting
   when the tool returns them.
4. **Why it moved:** break it down (campaign → ad set → ad, then placement, age, gender or country) before
   giving a cause. Use `ads_insights_anomaly_signal`, `ads_insights_performance_trend` and the benchmark tools
   where they help.
5. **Answer:** lead with the answer in one or two lines, then a short table, then what to look at next.
   Large results are saved to a file in the run's output folder; the command prints its path.

## What it can't do

- **No changes.** Creating, editing, activating, pausing or deleting campaigns, ad sets, ads, budgets,
  creatives or audiences is refused by the plugin. Say the change should be made in Ads Manager, and offer
  the numbers that support it.
- **Errors:**
  - "not connected" or "token refused": the Admin needs to enter a new system-user token on the client's
    PLUGINS → meta-ads → CONNECTION. Never ask anyone to paste a token in chat; if one is pasted, say to
    treat it as exposed and rotate it.
  - "no access to this account": the system user hasn't been given that ad account in Business Settings.
