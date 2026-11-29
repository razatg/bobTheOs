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
| `report --account ID --level L --period P` | **Numbers.** Spend, impressions, clicks, reach, the app funnel and their costs and rates, for one period or two (`--vs`). Every page fetched, checked against Meta's own total, saved as CSV. |
| `tools` | The reading tools available, each with its description and the arguments it takes. |
| `call <tool> --args '<json>'` | Runs one reading tool: for Meta's own analysis (anomaly, trend, benchmarks, opportunity score), creatives, previews and audiences. |

### `report`, for every number

| Option | Values |
|---|---|
| `--account` | the ad account id from `accounts` |
| `--level` | `ad_account`, `campaign` (default), `adset`, `ad` |
| `--period` | Bob's period words, the same as for Google Ads: `yesterday`, `last week` (last full Monday–Sunday), `wow`, `mom`, `mtd`, `yesterday_vs_sdlw`, or a date. Or `--from YYYY-MM-DD --to YYYY-MM-DD` |
| `--vs` | the period to compare with: `previous` (same length, just before), a period word, or `FROM..TO`. Words that already mean two periods (`wow`, `mom`, `mtd`) compare without it |
| `--by` | `total` (default), `day`, `week`: one row per entity, or per entity per day or week |
| `--breakdown` | `publisher_platform` (Facebook, Instagram, Threads, …) or `platform_position` (feed, stories, reels, …) |
| `--campaign` | only one campaign (its id) |

It prints the totals table (with the comparison and changes when there are two periods), the file paths and
any notes. Read the CSV with pandas for anything the summary doesn't show; don't add numbers up by hand.

- **Names are Meta's own**: `amount_spent` (spend), `mobile_app_install`, `omni_complete_registration`,
  `omni_add_to_cart`, `app_custom_event_fb_mobile_purchase`, `omni_purchase_values`, `reach`, `frequency`.
  Registration, add-to-cart and purchase value are Meta's "omni" fields: app and web together.
- **Worked out from totals**, never averaged: `cpm`, `ctr_percent`, `cpc`, `cost_per_install`,
  `cost_per_registration`, `cost_per_add_to_cart`, `cost_per_purchase`, the step-to-step funnel rates and
  `purchase_roas`.
- **With two periods** it also says why spend moved (volume vs CPM), why each funnel step moved (impressions ×
  click rate × events per click), and which entities moved spend and each step most.
- **Reach and frequency** are Meta's own totals for the period; never add reach across days, entities or
  platforms.
- **Read the notes**: `CHECK FAILED` (the rows don't add up to Meta's total: say so, don't hide it),
  `INCOMPLETE` (cut off at the page limit: narrow it), and "conversions may still rise" (the period ends within
  7 days of today).
- Each ad set's `optimization_goal` and `promoted_object` say what it optimises for: judge it on that event.
- With Advantage+ placements, the platform split is Meta's choice, not a setting: explain it, don't
  recommend moving spend between platforms unless placements are set by hand.

### `call`, for everything else

Meta changes tool arguments over time, so before the first `call` of a tool in a chat, run `tools` and use
the argument names it lists. Don't guess them. A `call` answer is one page: when it says MORE PAGES, use
`report` for totals.

## Method

1. **Account:** if the person didn't name one, run `accounts`. One account: use it. Several: ask which, by name.
2. **Period:** take the period the person gives and pass it to `report` as a period word or dates; say the
   dates it used. Compare like with like (same length, same weekdays): `--vs previous` does that.
3. **Numbers:** from `report`, never estimated or added up by hand. State the currency.
4. **Why it moved:** start from `report --vs` at campaign level, then go down (ad set, ad) and across
   (`--breakdown publisher_platform`) where it moved most. Use `ads_insights_anomaly_signal`,
   `ads_insights_performance_trend` and the benchmark tools as a second opinion.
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
