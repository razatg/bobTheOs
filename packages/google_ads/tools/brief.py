"""A bounded situation brief: the account's performance evidence. Bob's `./bob brief` adds its memory part
(goals, account rules, decision history) to what this prints."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
from pathlib import Path

from .platform import core
from .platform.dates import resolve_period_dates, today
from .performance.adhoc import AnalysisError, catalog
from .performance.adhoc_data import prepare_dataset, selected_account
from .performance.checks import evidence_status
from .platform.presentation import _aggregate_period_rows, _build_comparison_rows
from .platform.metrics import derive_metrics, number
from .performance.creatives import creative_baseline


def build_brief(*, focus: str = "all", period: str = "wow", offline: bool = False,
                max_fetches: int = 4, campaigns: tuple[str, ...] = (), question: str = "") -> dict:
    account, profile = selected_account(allow_local=True)
    if ":" in period:
        start, end = (dt.date.fromisoformat(value) for value in period.split(":"))
        if start > end:
            raise ValueError("period is reversed")
        windows = [(start, end)]
    else:
        windows = resolve_period_dates(period)
    result = {"account": account,
              "settings": {key: profile.get(key) for key in ("primary_goal", "cac_ceiling", "bid_budget_change_pct", "bid_budget_cooldown_days")},
              "sections": {}, "next_looks": catalog(), "fetches": 0}
    datasets = ["campaign_network_period"]
    if focus in {"all", "bids"}:
        datasets.append("bid_budget_inputs")
    if focus in {"all", "creative"}:
        datasets.append("creative_period")
    datasets.append("change_history")
    prepared_rows = {}
    for dataset in datasets:
        periods = windows[:2] if dataset in {"campaign_network_period", "creative_period"} else windows[:1]
        for index, (start, end) in enumerate(periods):
            section = f"{dataset}:{'current' if index == 0 else 'baseline'}"
            try:
                # Always try local preparation first. Only absent evidence consumes fetch budget.
                try:
                    prepared, metadata = _prepare(dataset, start, end, question, False)
                except AnalysisError:
                    if offline or result["fetches"] >= max_fetches:
                        raise AnalysisError("evidence unavailable within the fetch budget")
                    result["fetches"] += 1
                    prepared, metadata = _prepare(dataset, start, end, question, True)
                rows = [row for row in prepared.rows if not campaigns or str(row.get("campaign_id")) in campaigns]
                prepared_rows[section] = rows
                source = Path(metadata["source"])
                result["sections"][section] = {
                    "status": "available", "rows": len(rows),
                    "preview": sorted(rows, key=lambda row: float(row.get("cost") or 0), reverse=True)[:10],
                    "preview_truncated": len(rows) > 10,
                    "source": str(source.relative_to(core.STATE_ROOT)),
                    "data_status": evidence_status(source, start, end, on_date=today()),
                }
                if dataset == "campaign_network_period":
                    result["sections"][section]["account_totals"] = _aggregate_period_rows(rows, ["customer_id"], str(profile.get("primary_goal", "in_app_conversions")))
                if dataset == "creative_period":
                    creative_rows = [dict(row, **derive_metrics(
                        {key: number(row.get(key)) for key in ('cost', 'impressions', 'clicks', 'installs', 'in_app_conversions')},
                        str(profile.get('primary_goal', 'in_app_conversions')))) for row in rows]
                    flags = creative_baseline(creative_rows, float(profile.get('creative_min_impressions', 50000)), str(profile.get('primary_goal', 'in_app_conversions')))
                    result['sections'][section]['baseline'] = {
                        'low_action_count': sum(row['flag'] == 'low-action' for row in flags),
                        'low_watch_count': sum(row['flag'] == 'low-watch' for row in flags),
                        'preview': flags[:10], 'preview_truncated': len(flags) > 10}
            except (AnalysisError, OSError, ValueError, SystemExit) as exc:
                result["sections"][section] = {"status": "unavailable", "reason": str(exc)[:300]}
    current = prepared_rows.get('campaign_network_period:current')
    baseline = prepared_rows.get('campaign_network_period:baseline')
    if current is not None and baseline is not None:
        drivers = _build_comparison_rows(current, baseline, ['campaign_id', 'network'], str(profile.get('primary_goal', 'in_app_conversions')))
        result['performance_drivers'] = sorted(drivers, key=lambda row: abs(float(row.get('current_cost') or 0) - float(row.get('baseline_cost') or 0)), reverse=True)[:10]
    if focus in {'all', 'bids'}:
        result['baseline'] = _baseline(profile)
    return {**result, 'entities': list(campaigns)}   # Bob's brief adds their decision history


def _baseline(profile):
    from .bid_budget import bid_budget_recommend
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            bid_budget_recommend(argparse.Namespace(goal=profile.get('primary_goal'), cac_ceiling=None,
                change_pct=None, trend=None, bid_budget=None, dry_run=True))
        return {'status': 'available', 'summary': output.getvalue()[:12000], 'truncated': len(output.getvalue()) > 12000}
    except (SystemExit, OSError, ValueError):
        return {'status': 'unavailable', 'reason': 'Exact baseline windows or inputs unavailable; use registered drill-downs.'}


def _prepare(dataset, start, end, question, allow_fetch):
    # Existing fetch/aggregate commands write progress; the brief's stdout stays valid JSON.
    with contextlib.redirect_stdout(io.StringIO()):
        return prepare_dataset(dataset, str(start), str(end), "situation brief", question or "Situation brief",
                               f"brief-{dataset}", allow_fetch=allow_fetch, allow_local=True)


def _run(args):
    account, _ = selected_account(allow_local=True)
    if getattr(args, "account", None) and args.account.replace("-", "") != account:
        raise ValueError("requested account differs from the selected account")
    output = build_brief(focus=args.focus, period=args.period, offline=args.offline,
                         max_fetches=args.max_fetches, campaigns=tuple(args.campaigns or ()), question=args.question)
    print(json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False))


def register_commands(sub):
    brief = sub.add_parser("brief", help="bounded situation evidence, goals, rules and decision history")
    brief.add_argument("--account")
    brief.add_argument("--focus", choices=["all", "performance", "bids", "creative"], default="all")
    brief.add_argument("--period", default="wow")
    brief.add_argument("--campaigns", nargs="*")
    brief.add_argument("--offline", action="store_true")
    brief.add_argument("--max-fetches", type=int, choices=range(0, 9), default=4,
                       help="maximum dataset preparations needing a fetch; each may use seven-day chunks")
    brief.add_argument("--question", default="")
    brief.add_argument("--json", action="store_true", help="JSON is the default output")
    brief.set_defaults(func=_run)
