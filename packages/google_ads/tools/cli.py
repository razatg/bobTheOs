"""Google Ads' commands, as Bob runs them in the plugin's sandbox (run.py): `python run.py <command> ...`.

The parsers came unchanged from Bob's old command line.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .performance.analysis import STEPS as ANALYSIS_STEPS, analysis, metric_values
from .performance.fetch import fetch, bootstrap, log_pull_cmd
from .performance.aggregate import aggregate
from .performance.compare import compare_weeks, compare_months, slice_campaigns
from .performance.validation import validate_manual, check_config
from .performance.creatives import slice_creatives
from .performance.manifest import data_manifest
from .bid_budget import (bid_budget_recommend, bid_budget_validate, bid_budget_propose, bid_budget_retrospective)
from .static_banners import suggest_static_banners, suggest_static_variants, static_variants_propose
from .creative_copy import suggest_creative_copy, creative_copy_propose


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="google-ads", description="Google Ads' commands")
    sub = parser.add_subparsers(dest="command", required=True)
    from .brief import register_commands
    register_commands(sub)

    fetch_parser = sub.add_parser("fetch", help="run one GARF query")
    fetch_parser.add_argument("--query", required=True)
    fetch_parser.add_argument("--days", type=int)
    fetch_parser.add_argument("--from", dest="from_date")
    fetch_parser.add_argument("--to")
    fetch_parser.add_argument("--account")
    fetch_parser.add_argument("--config")
    fetch_parser.add_argument("--run-id")
    fetch_parser.add_argument("--dry-run", action="store_true")
    fetch_parser.add_argument("--reason", default="", help="why this data is being fetched — logged to logs/pull-log.jsonl")
    fetch_parser.add_argument("--question", default="", help="user's exact question — logged for audit trail")
    fetch_parser.add_argument("--force", action="store_true", help="re-fetch even if file already exists")
    fetch_parser.add_argument("--quiet", action="store_true", help="print only a compact pull result")
    fetch_parser.set_defaults(func=fetch)

    boot_parser = sub.add_parser("bootstrap", help="run first-pull query set")
    boot_parser.add_argument("--from", dest="from_date")
    boot_parser.add_argument("--to")
    boot_parser.add_argument("--account")
    boot_parser.add_argument("--config")
    boot_parser.add_argument("--run-id")
    boot_parser.add_argument("--dry-run", action="store_true")
    boot_parser.add_argument("--keep-going", action="store_true")
    boot_parser.add_argument("--reason", default="", help="why bootstrap is running — logged to logs/pull-log.jsonl")
    boot_parser.add_argument("--question", default="", help="user's exact question — logged for audit trail")
    boot_parser.add_argument("--force", action="store_true", help="re-fetch all windows even if files exist")
    boot_parser.add_argument("--quiet", action="store_true", help="print only compact pull results")
    boot_parser.set_defaults(func=bootstrap)

    lp_parser = sub.add_parser("log-pull", help="write a log entry without fetching (for cache hits)")
    lp_parser.add_argument("--query", required=True)
    lp_parser.add_argument("--from", dest="from_date", default="")
    lp_parser.add_argument("--to", default="")
    lp_parser.add_argument("--account", default="")
    lp_parser.add_argument("--reason", default="")
    lp_parser.add_argument("--question", default="")
    lp_parser.add_argument("--outcome", default="skipped_wiki", choices=["skipped_wiki", "skipped_raw", "fetched"])
    lp_parser.set_defaults(func=log_pull_cmd)

    agg_parser = sub.add_parser("aggregate", help="create processed aggregates")
    agg_parser.add_argument("--source")
    agg_parser.add_argument(
        "--grain",
        default="account_daily",
        choices=[
            "account_daily",
            "account_network_period",
            "campaign_network_period",
            "campaign_reach_period",
            "adgroup_network_period",
            "campaign_primary_conversion_period",
            "adgroup_primary_conversion_period",
            "bid_budget_inputs",
            "change_history",
            "creative_period",
            "campaign_weekly_trend",
        ],
    )
    agg_parser.add_argument("--input")
    agg_parser.add_argument("--from", dest="from_date", help="select raw period start date (YYYY-MM-DD)")
    agg_parser.add_argument("--to", help="select raw period end date (YYYY-MM-DD)")
    agg_parser.add_argument("--output")
    agg_parser.add_argument("--customer")
    agg_parser.add_argument("--goal", choices=["installs", "in_app_conversions"])
    agg_parser.set_defaults(func=aggregate)

    val_parser = sub.add_parser("validate-manual", help="validate Bob aggregate against manual aggregate")
    val_parser.add_argument("--bob", required=True)
    val_parser.add_argument("--manual", required=True)
    val_parser.add_argument("--mapping")
    val_parser.add_argument("--grain", default="date")
    val_parser.add_argument("--output-prefix")
    val_parser.set_defaults(func=validate_manual)

    cfg_parser = sub.add_parser("check-config", help="check Google Ads config shape without printing secrets")
    cfg_parser.add_argument("--config")
    cfg_parser.add_argument("--account")
    cfg_parser.set_defaults(func=check_config)

    wk_parser = sub.add_parser("compare-weeks", help="compare performance across two ISO calendar weeks")
    wk_parser.add_argument("--week", type=int, help="current ISO week number (default: last complete week)")
    wk_parser.add_argument("--vs", type=int, help="baseline ISO week number (default: current - 1)")
    wk_parser.add_argument("--year", type=int, help="ISO year for current week (default: current year)")
    wk_parser.add_argument("--grain", default="both", choices=["account", "campaign", "adgroup", "both"])
    wk_parser.add_argument("--name-contains", help="filter campaigns by name substring")
    wk_parser.add_argument("--output", help="write campaign comparison CSV to this path")
    wk_parser.add_argument("--output-account", help="write account comparison CSV to this path")
    wk_parser.add_argument("--goal", choices=["installs", "in_app_conversions"])
    wk_parser.add_argument("--all-metrics", action="store_true", help="show full metric table; use --reach-metrics to include Users/Frequency")
    wk_parser.add_argument("--reach-metrics", action="store_true", help="include opt-in Users/Frequency for individual campaign rows")
    wk_parser.add_argument("--network-split", action="store_true", help="keep campaign comparisons split by network")
    wk_parser.add_argument("--summary", action="store_true", help="print a compact driver summary; keep full rows in --output")
    wk_parser.add_argument("--top", type=int, default=10, help="number of summary drivers to print (default: 10)")
    wk_parser.set_defaults(func=compare_weeks)

    mo_parser = sub.add_parser("compare-months", help="compare MTD or full-month performance across two calendar months")
    mo_parser.add_argument("--month", type=int, help="current month 1–12 (default: current month)")
    mo_parser.add_argument("--vs", type=int, help="baseline month 1–12 (default: current - 1)")
    mo_parser.add_argument("--year", type=int, help="year for the current month (default: current year)")
    mo_parser.add_argument("--full", action="store_true", help="compare full calendar months instead of MTD")
    mo_parser.add_argument("--grain", default="both", choices=["account", "campaign", "adgroup", "both"])
    mo_parser.add_argument("--name-contains", help="filter campaigns by name substring")
    mo_parser.add_argument("--output", help="write campaign comparison CSV to this path")
    mo_parser.add_argument("--output-account", help="write account comparison CSV to this path")
    mo_parser.add_argument("--goal", choices=["installs", "in_app_conversions"])
    mo_parser.add_argument("--all-metrics", action="store_true", help="show full metric table; use --reach-metrics to include Users/Frequency")
    mo_parser.add_argument("--reach-metrics", action="store_true", help="include opt-in Users/Frequency for individual campaign rows")
    mo_parser.add_argument("--network-split", action="store_true", help="keep campaign comparisons split by network")
    mo_parser.add_argument("--summary", action="store_true", help="print a compact driver summary; keep full rows in --output")
    mo_parser.add_argument("--top", type=int, default=10, help="number of summary drivers to print (default: 10)")
    mo_parser.set_defaults(func=compare_months)

    slice_parser = sub.add_parser("slice-campaigns", help="compare a name-filtered campaign segment across two periods")
    slice_parser.add_argument("--name-contains", required=True, help="case-insensitive substring filter on campaign_name")
    slice_parser.add_argument(
        "--period",
        default="yesterday_vs_sdlw",
        choices=["yesterday_vs_sdlw", "wow", "mom", "mtd"],
        help="period pair for auto-detecting processed campaign-network files",
    )
    slice_parser.add_argument("--current", help="current period: YYYY-MM-DD..YYYY-MM-DD, or a processed campaign-network CSV")
    slice_parser.add_argument("--baseline", help="baseline period: YYYY-MM-DD..YYYY-MM-DD, or a processed campaign-network CSV")
    slice_parser.add_argument("--output", help="write full comparison CSV to this path")
    slice_parser.add_argument("--output-network", help="write campaign × network comparison CSV to this path")
    slice_parser.add_argument("--goal", choices=["installs", "in_app_conversions"])
    slice_parser.add_argument("--all-metrics", action="store_true", help="show full metric table; use --reach-metrics to include Users/Frequency")
    slice_parser.add_argument("--reach-metrics", action="store_true", help="include opt-in Users/Frequency for individual campaign rows")
    slice_parser.add_argument("--network-split", action="store_true", help="show campaign × network rows plus segment network rollup")
    slice_parser.add_argument("--summary", action="store_true", help="print a compact driver summary; keep full rows in --output")
    slice_parser.add_argument("--top", type=int, default=10, help="number of summary drivers to print (default: 10)")
    slice_parser.set_defaults(func=slice_campaigns)

    an_parser = sub.add_parser("analysis", help="one step of Bob's analysis tools (catalog, prepare, analyze, ...)")
    an_parser.add_argument("step", choices=sorted(ANALYSIS_STEPS))
    an_parser.add_argument("--request", default="{}", help="the step's request, as JSON")
    an_parser.add_argument("--code", help="verify: the exploration's code file")
    an_parser.add_argument("--result", help="verify: the exploration's result file")
    an_parser.set_defaults(func=analysis)

    mv_parser = sub.add_parser("metric-values", help="a decision's metrics over one evidence file (decision review)")
    mv_parser.add_argument("--rows", required=True, help="processed CSV covering exactly the observation window")
    mv_parser.add_argument("--from", dest="from_date", required=True)
    mv_parser.add_argument("--to", dest="to_date", required=True)
    mv_parser.add_argument("--entity", default="{}", help="JSON: the columns and values the prediction is about")
    mv_parser.add_argument("--metrics", required=True, help="comma-separated metric names")
    mv_parser.add_argument("--goal", default="in_app_conversions")
    mv_parser.set_defaults(func=metric_values)

    manifest_parser = sub.add_parser("data-manifest", help="summarise available raw and processed data for one account")
    manifest_parser.add_argument("--account", help="customer ID (default: active account)")
    manifest_parser.add_argument("--query", help="filter by query or processed grain")
    manifest_parser.add_argument("--from", dest="from_date", help="include windows ending on or after this date")
    manifest_parser.add_argument("--to", help="include windows starting on or before this date")
    manifest_parser.set_defaults(func=data_manifest)

    sc_parser = sub.add_parser("slice-creatives", help="flag LOW-label creatives vs campaign averages")
    sc_parser.add_argument("--min-impressions", type=float, help="minimum impressions threshold (default: profile.creative_min_impressions or 50000)")
    sc_parser.add_argument("--output", help="write full flagged CSV to this path")
    sc_parser.set_defaults(func=slice_creatives)

    scc_parser = sub.add_parser("suggest-creative-copy",
        help="generate copy plan + compact agent prompt for LOW-action vs BEST text assets")
    scc_parser.add_argument("--min-impressions", type=float, help="minimum impressions (default: profile or 50000)")
    scc_parser.add_argument("--output-dir", help="directory for plan + prompt files (default: wiki/action-items/)")
    scc_parser.add_argument("--batch-size", type=int, default=25,
        help="max assets per batch prompt file (default: 25)")
    scc_parser.set_defaults(func=suggest_creative_copy)

    ssb_parser = sub.add_parser("suggest-static-banners",
        help="create the quarterly static banner design guide from BEST image assets")
    ssb_parser.add_argument("--input", help="explicit processed creative CSV (default: newest account creative slice)")
    ssb_parser.add_argument("--customer", help="customer ID for selecting account-scoped wiki/data paths")
    ssb_parser.add_argument("--min-impressions", type=float, help="minimum impressions (default: profile or 50000)")
    ssb_parser.add_argument("--strategy-json", help="structured JSON returned by the static-banner-strategist subagent")
    ssb_parser.add_argument("--force", action="store_true", help="regenerate even if the static-banner strategy guide is younger than 90 days")
    ssb_parser.add_argument("--data-only-diagnostic", action="store_true",
        help="write a diagnostic markdown without strategist visual analysis")
    ssb_parser.set_defaults(func=suggest_static_banners)

    ssv_parser = sub.add_parser("suggest-static-variants",
        help="prepare LOW, campaign, or named static images for source-guided variants")
    ssv_parser.add_argument("--input", help="explicit processed creative CSV (default: newest account creative slice)")
    ssv_parser.add_argument("--customer", help="customer ID for selecting account-scoped wiki/data paths")
    ssv_parser.add_argument("--min-impressions", type=float, help="minimum impressions (default: profile or 50000)")
    ssv_parser.add_argument("--selection", choices=["low", "campaign", "assets"], default="low",
                            help="source selection; campaign and assets use the unfiltered image inventory")
    ssv_parser.add_argument("--campaign-id", help="exact campaign ID for --selection campaign")
    ssv_parser.add_argument("--asset-ids", help="comma-separated image asset IDs for --selection assets")
    ssv_parser.set_defaults(func=suggest_static_variants)

    svp_parser = sub.add_parser("static-variants-propose",
        help="the proposal to put a creative's ready images into its ads: checked offline, with its approval hash")
    svp_parser.add_argument("--creative", required=True, help="creative.json of a creative made from this account's image set")
    svp_parser.set_defaults(func=static_variants_propose)

    copy_propose_parser = sub.add_parser('creative-copy-propose', help='save final creative choices without Ads writes')
    copy_propose_parser.add_argument('--plan', required=True)
    copy_propose_parser.add_argument('--changes-json', required=True)
    copy_propose_parser.add_argument('--output', required=True)
    copy_propose_parser.set_defaults(func=creative_copy_propose)

    bb_rec_parser = sub.add_parser("bid-budget-recommend", help="generate bid/budget recommendations from weekly trend")
    bb_rec_parser.add_argument("--trend", help="explicit campaign-trend CSV (must match the selected account's exact current W0 window)")
    bb_rec_parser.add_argument("--bid-budget", help="explicit bid_budget_inputs raw CSV (default: newest for the selected account)")
    bb_rec_parser.add_argument("--output", help="write recommendation CSV to this path")
    bb_rec_parser.add_argument("--yaml-output", help="write mutation plan YAML to this path")
    bb_rec_parser.add_argument("--goal", choices=["installs", "in_app_conversions"], help="override primary goal from profile")
    bb_rec_parser.add_argument("--cac-ceiling", help="skip campaigns with CPA above this value (default: profile.cac_ceiling or 200)")
    bb_rec_parser.add_argument("--change-pct", help="bid/budget change magnitude in %% (default: profile.bid_budget_change_pct or 10, capped at 20)")
    bb_rec_parser.add_argument("--dry-run", action="store_true", help="print recommendation table without writing files")
    bb_rec_parser.set_defaults(func=bid_budget_recommend)

    bb_validate_parser = sub.add_parser("bid-budget-validate", help="offline draft check and approval hash; no Google Ads requests")
    bb_validate_parser.add_argument("--plan", required=True)
    bb_validate_parser.set_defaults(func=bid_budget_validate)
    bb_propose_parser = sub.add_parser('bid-budget-propose', help='save an evidence-backed departure from a baseline; no Ads writes')
    bb_propose_parser.add_argument('--plan', required=True)
    bb_propose_parser.add_argument('--changes-json', required=True)
    bb_propose_parser.add_argument('--output', required=True)
    bb_propose_parser.set_defaults(func=bid_budget_propose)

    bb_retro_parser = sub.add_parser("bid-budget-retrospective", help="evaluate whether applied bid/budget changes are working")
    bb_retro_parser.add_argument("--plan", required=True, help="path to applied bid-budget YAML plan")
    bb_retro_parser.set_defaults(func=bid_budget_retrospective)

    return parser


OUTPUT_OPTIONS = ("output", "output_account", "output_network", "output_prefix", "yaml_output", "output_dir")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    for name in OUTPUT_OPTIONS:   # printed in full, so whoever ran the command can open what it wrote
        if getattr(args, name, None):
            setattr(args, name, str(Path(getattr(args, name)).expanduser().resolve()))
    args.func(args)
    return 0
