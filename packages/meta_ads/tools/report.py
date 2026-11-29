"""Meta reports made the same way every time: fixed fields per level (reports.yaml, Meta's own names), every
page fetched, Meta's nested answer unpacked into numbers, ratios worked out from totals, and the rows checked
against Meta's own total. Periods use Bob's date words (kernel.dates), so "last week" means what it means for
Google Ads. With two periods, the second is the comparison: what changed, why spend and each funnel step moved,
and which entities moved it.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kernel.dates import resolve_period_dates, today  # noqa: E402
from kernel.errors import CommandError  # noqa: E402
from lib.bob.platform.metrics import format_float, number, ratio  # noqa: E402

SPEC = yaml.safe_load(Path(__file__).with_name("reports.yaml").read_text())
SUMMED: list[str] = list(SPEC["summed"])
NOT_SUMMED: list[str] = list(SPEC["not_summed"])
LEVELS = tuple(SPEC["attributes"])
INCREMENTS = {"total": "all_days", "day": "1", "week": "7"}
MAX_PAGES = 50
NOT_FINAL_DAYS = 7          # conversions keep arriving inside Meta's usual 7-day click window
CHECK_TOLERANCE = 0.005     # rows may differ from Meta's total by rounding, never by more than 0.5%
DRIVERS = 5

Window = tuple[dt.date, dt.date]
Call = Callable[[str, dict], dict]


class ReportError(Exception):
    """A problem to tell the person in plain words."""


# ---- periods ---------------------------------------------------------------------------------------------

def windows(period: str, start: str, end: str, vs: str) -> list[Window]:
    """The period asked for and, when there is one, the period to compare it with (at most two)."""
    if start or end:
        if not (start and end):
            raise ReportError("give both --from and --to (YYYY-MM-DD)")
        found = [(_day(start), _day(end))]
    elif period:
        found = _named(period)
    else:
        raise ReportError("give --period (e.g. 'last week', 'yesterday', 'wow', 'mtd', '2026-11-27') "
                          "or --from and --to")
    if vs:
        found = found[:1] + [_against(found[0], vs)]
    for first, last in found:
        if first > last:
            raise ReportError(f"the period {first} to {last} ends before it starts")
    return found[:2]


def _named(period: str) -> list[Window]:
    try:
        return resolve_period_dates(period)
    except CommandError as exc:
        raise ReportError(f"{exc.message}. Use a Bob period word or --from/--to.") from None


def _day(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text.strip())
    except ValueError:
        raise ReportError(f"'{text}' is not a date; use YYYY-MM-DD") from None


def _against(current: Window, vs: str) -> Window:
    if vs == "previous":
        days = (current[1] - current[0]).days + 1
        return current[0] - dt.timedelta(days=days), current[0] - dt.timedelta(days=1)
    if ".." in vs:
        first, last = vs.split("..", 1)
        return _day(first), _day(last)
    return _named(vs)[0]


# ---- fetching --------------------------------------------------------------------------------------------

def request(account: str, level: str, window: Window, by: str, breakdown: str, campaign: str) -> dict:
    args = {"ad_account_id": account, "level": level, "fields": SPEC["attributes"][level] + SUMMED + NOT_SUMMED,
            "time_range": json.dumps({"since": window[0].isoformat(), "until": window[1].isoformat()}),
            "time_increment": INCREMENTS[by], "reporting_purpose": ["metric_lookup"],
            "include_additional_context": False}
    if breakdown:
        args["breakdowns"] = [breakdown]
    if campaign and level == "campaign":
        args["object_ids"] = [campaign]
    elif campaign and level in ("adset", "ad"):
        args["filtering"] = [{"field": "campaign.id", "operator": "IN", "value": [campaign]}]
    return args


def fetch(call: Call, args: dict) -> tuple[list[dict], list[str]]:
    """Every page of one request, unpacked; notes say what the reader must know (a cut-off, Meta's hints)."""
    rows, notes, args = [], [], dict(args)
    for _ in range(MAX_PAGES):
        body = call("ads_get_ad_entities", args)
        if "ad_entities" not in body:
            raise ReportError("Meta answered without rows" + (f" (it started job {body['job_id']}; collect it with "
                              "`call ads_get_async_result`)" if body.get("job_id") else f": {str(body)[:300]}"))
        entities = body["ad_entities"]
        rows += [flat(row) for row in (json.loads(entities) if isinstance(entities, str) else entities or [])]
        notes += [f"Meta suggests a further read: {json.dumps(step)[:300]}" for step in body.get("next_actions") or []]
        cursor = (body.get("pagination") or {}).get("next_cursor")
        if not cursor:
            return rows, notes
        args["cursor"] = cursor
    notes.append(f"INCOMPLETE: stopped after {MAX_PAGES} pages; narrow it (--campaign, a shorter period or a "
                 "higher level) before trusting totals")
    return rows, notes


def flat(row: dict) -> dict:
    """One Meta row as plain values: {"value": "542.84", "unit": "INR"} becomes 542.84 plus a currency column,
    metrics become numbers, and structures (targeting, learning stage) stay readable as JSON."""
    out: dict = {}
    for key, value in row.items():
        if isinstance(value, dict) and "value" in value:
            out[key] = value["value"]
            if value.get("unit"):
                out["currency"] = value["unit"]
        elif isinstance(value, (dict, list)):
            out[key] = json.dumps(value, ensure_ascii=False)
        else:
            out[key] = value
    for metric in SUMMED + NOT_SUMMED:
        if metric in out:
            out[metric] = number(out[metric])
    return out


def keep(rows: list[dict], level: str) -> tuple[list[dict], list[str]]:
    """Drop Meta's empty filler rows (no entity, no numbers); keep and flag any unnamed row that has numbers."""
    if level == "ad_account":
        return rows, []
    kept = [row for row in rows if row.get("id") or any(row.get(metric) for metric in SUMMED)]
    unnamed = sum(1 for row in kept if not row.get("id"))
    return kept, [f"{unnamed} rows with numbers but no {level} id are kept as they came"] if unnamed else []


# ---- arithmetic ------------------------------------------------------------------------------------------

def totals(rows: list[dict]) -> dict[str, float]:
    return {metric: sum(number(row.get(metric)) for row in rows) for metric in SUMMED}


def derived(values: dict[str, float]) -> dict[str, str]:
    """Ratios from totals (Bob's shared `ratio`: NA when there is nothing to divide by)."""
    return {name: ratio(values.get(top, 0.0), values.get(bottom, 0.0), scale)
            for name, (top, bottom, scale) in SPEC["derived"].items()}


def by_entity(rows: list[dict], breakdown: str) -> dict[tuple[str, str], dict]:
    """Rows added up per entity (and platform), across days: what a comparison lines up."""
    grouped: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = (str(row.get("id") or "account"), str(row.get(breakdown, "")) if breakdown else "")
        entry = grouped.setdefault(key, {"name": row.get("name", ""), **{m: 0.0 for m in SUMMED}})
        for metric in SUMMED:
            entry[metric] += number(row.get(metric))
    return grouped


def check(rows: list[dict], reference: dict) -> list[str]:
    """The rows against Meta's own total for the same period: spend, impressions and installs must agree."""
    added = totals(rows)
    problems = []
    for metric in ("amount_spent", "impressions", "mobile_app_install"):
        ours, meta = added[metric], number(reference.get(metric))
        if abs(ours - meta) > max(1.0, CHECK_TOLERANCE * meta):
            problems.append(f"{metric}: rows add up to {format_float(ours)}, Meta's total is {format_float(meta)}")
    return problems


def spend_split(now: dict, before: dict) -> tuple[float, float]:
    """The spend change as volume (more or fewer impressions at the old CPM) plus price (the CPM change)."""
    old_cpm = before["amount_spent"] / before["impressions"] if before["impressions"] else 0.0
    new_cpm = now["amount_spent"] / now["impressions"] if now["impressions"] else 0.0
    volume = (now["impressions"] - before["impressions"]) * old_cpm
    return volume, now["impressions"] * (new_cpm - old_cpm)


def funnel_split(now: dict, before: dict, event: str) -> dict[str, str]:
    """An event's change as impressions × click rate × events per click (each part's % change)."""
    def parts(values: dict) -> tuple[float, float, float]:
        clicks = values["clicks"]
        return (values["impressions"], clicks / values["impressions"] if values["impressions"] else 0.0,
                values[event] / clicks if clicks else 0.0)
    return {name: _pct(a, b) for name, a, b in zip(("impressions", "click rate", f"{event} per click"),
                                                   parts(now), parts(before))}


def _pct(now: float, before: float) -> str:
    return "NA" if not before else f"{(now - before) / before * 100:+.1f}%"


def drivers(now: dict, before: dict, metric: str, limit: int = DRIVERS) -> list[tuple[str, float, str]]:
    """The entities that moved a metric most: (name, change, share of all movement). Shares are of the summed
    size of every entity's change, so they stay between 0 and 100% even when big moves cancel each other out."""
    changes = {key: now.get(key, {}).get(metric, 0.0) - before.get(key, {}).get(metric, 0.0)
               for key in set(now) | set(before)}
    movement = sum(abs(change) for change in changes.values())
    moves = []
    for key, change in changes.items():
        name = (now.get(key) or before.get(key) or {}).get("name") or key[0]
        moves.append((name + (f" · {key[1]}" if key[1] else ""), change,
                      f"{abs(change) / movement * 100:.0f}%" if movement else "NA"))
    return sorted(moves, key=lambda move: abs(move[1]), reverse=True)[:limit]


def not_final(window: Window) -> str | None:
    if window[1] >= today() - dt.timedelta(days=NOT_FINAL_DAYS):
        return (f"{window[0]} to {window[1]} ends within {NOT_FINAL_DAYS} days of today: conversions may still "
                "rise as Meta attributes them")
    return None


# ---- files -----------------------------------------------------------------------------------------------

def columns(rows: list[dict], level: str, breakdown: str) -> list[str]:
    first = [c for c in ("date_start", "date_stop") if any(c in row for row in rows)]
    first += [breakdown] if breakdown else []
    known = first + SPEC["attributes"][level] + ["currency"] + SUMMED + NOT_SUMMED + list(SPEC["derived"])
    extra = sorted({key for row in rows for key in row} - set(known))
    return [c for c in known if c in SPEC["derived"] or any(c in row for row in rows)] + extra


def write(path: Path, rows: list[dict], fields: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: (format_float(v) if isinstance(v, float) else v) for k, v in row.items()})
    return path


def output_dir() -> Path:
    return Path(os.environ.get("BOB_OUTPUT_DIR") or ".")


def stamp(window: Window) -> str:
    return f"{window[0]}_{window[1]}"


# ---- the command -----------------------------------------------------------------------------------------

def run_report(call: Call, account: str, level: str, *, period: str = "", start: str = "", end: str = "",
               vs: str = "", by: str = "total", breakdown: str = "", campaign: str = "") -> str:
    """Fetch, check and save one report (two with a comparison); return the summary to print."""
    _validate(account, level, by, breakdown)
    account = account.strip().removeprefix("act_")
    results = [_period(call, account, level, window, by, breakdown, campaign)
               for window in windows(period, start, end, vs)]
    lines = [_title(account, level, by, breakdown, campaign, results)]
    lines += [f"- {label}: {r['window'][0]} to {r['window'][1]}, {len(r['rows'])} rows → {r['file']}"
              for label, r in zip(("now", "before"), results)]
    lines += _totals_table(results)
    if len(results) == 2:
        lines += _comparison(results, level, breakdown)
    else:
        lines += _top_rows(results[0]["rows"], breakdown)
    lines += _notes(results)
    return "\n".join(lines)


def _validate(account: str, level: str, by: str, breakdown: str) -> None:
    if not account.strip():
        raise ReportError("give --account (an ad account id from `accounts`)")
    if level not in LEVELS:
        raise ReportError(f"--level must be one of {', '.join(LEVELS)}")
    if by not in INCREMENTS:
        raise ReportError(f"--by must be one of {', '.join(INCREMENTS)}")
    if breakdown and breakdown not in SPEC["breakdowns"]:
        raise ReportError(f"--breakdown must be one of {', '.join(SPEC['breakdowns'])}")


def _period(call: Call, account: str, level: str, window: Window, by: str, breakdown: str, campaign: str) -> dict:
    rows, notes = fetch(call, request(account, level, window, by, breakdown, campaign))
    rows, unnamed = keep(rows, level)
    for row in rows:
        row.update(derived(row))
    reference_level = "campaign" if campaign else "ad_account"
    if level == reference_level and not breakdown and by == "total":
        reference = rows[0] if len(rows) == 1 else {}
        problems = []
    else:
        reference_rows, reference_notes = fetch(call, request(account, reference_level, window, "total", "", campaign))
        notes += reference_notes
        reference = reference_rows[0] if reference_rows else {}
        problems = check(rows, reference) if reference_rows else ["Meta returned no total to check the rows against"]
    name = f"meta-report-{level}{'-' + breakdown if breakdown else ''}-{by}-{stamp(window)}.csv"
    file = write(output_dir() / name, rows, columns(rows, level, breakdown))
    return {"window": window, "rows": rows, "notes": notes + unnamed, "problems": problems, "file": file,
            "totals": totals(rows), "reference": reference,
            "currency": next((row["currency"] for row in rows if row.get("currency")), "")}


def _title(account: str, level: str, by: str, breakdown: str, campaign: str, results: list[dict]) -> str:
    scope = f"campaign {campaign}" if campaign else f"account {account}"
    split = f" by {breakdown}" if breakdown else ""
    currency = results[0]["currency"] or "account currency"
    return f"Meta report: {level}{split}, {by}, {scope}, amounts in {currency}. Meta's field names."


def _totals_table(results: list[dict]) -> list[str]:
    values = []
    for r in results:
        merged = {**r["totals"], **{m: number(r["reference"].get(m)) for m in NOT_SUMMED if r["reference"]}}
        values.append({**{k: format_float(v) for k, v in merged.items()}, **derived(r["totals"])})
    names = SUMMED + [m for m in NOT_SUMMED if results[0]["reference"]] + list(SPEC["derived"])
    if len(values) == 1:
        return ["", "| total | value |", "|---|---|"] + [f"| {n} | {values[0].get(n, 'NA')} |" for n in names]
    lines = ["", "| total | now | before | change |", "|---|---|---|---|"]
    for n in names:
        now, before = values[0].get(n, "NA"), values[1].get(n, "NA")
        lines.append(f"| {n} | {now} | {before} | {_pct(number(now), number(before))} |")
    return lines + ["(reach and frequency are Meta's own totals for the period, never added up)"]


def _comparison(results: list[dict], level: str, breakdown: str) -> list[str]:
    now, before = results[0]["totals"], results[1]["totals"]
    volume, price = spend_split(now, before)
    lines = ["", f"Why spend moved: volume (impressions at the old CPM) {volume:+,.2f}, "
             f"price (the CPM change) {price:+,.2f}."]
    for event in SPEC["funnel"]:
        parts = ", ".join(f"{name} {change}" for name, change in funnel_split(now, before, event).items())
        lines.append(f"Why {event} moved ({_pct(now[event], before[event])}): {parts}.")
    grouped_now, grouped_before = by_entity(results[0]["rows"], breakdown), by_entity(results[1]["rows"], breakdown)
    if level != "ad_account" or breakdown:
        for metric, limit in [("amount_spent", DRIVERS)] + [(event, 3) for event in SPEC["funnel"]]:
            moves = drivers(grouped_now, grouped_before, metric, limit)
            lines.append(f"Moved {metric} most: " + "; ".join(f"{n} {c:+,.2f} ({s} of all movement)" for n, c, s in moves) + ".")
    path = _write_comparison(grouped_now, grouped_before, level, breakdown, results)
    return lines + [f"Side by side per entity: {path}"]


def _write_comparison(now: dict, before: dict, level: str, breakdown: str, results: list[dict]) -> Path:
    rows = []
    for key in sorted(set(now) | set(before)):
        a, b = now.get(key, {m: 0.0 for m in SUMMED}), before.get(key, {m: 0.0 for m in SUMMED})
        row = {"id": key[0], "name": a.get("name") or b.get("name", ""), **({breakdown: key[1]} if breakdown else {})}
        for metric in SUMMED:
            row |= {f"{metric}_now": a[metric], f"{metric}_before": b[metric], f"{metric}_change": a[metric] - b[metric]}
        da, db = derived(a), derived(b)
        for name in SPEC["derived"]:
            row |= {f"{name}_now": da[name], f"{name}_before": db[name]}
        rows.append(row)
    fields = list(rows[0]) if rows else ["id", "name"]
    name = f"meta-compare-{level}{'-' + breakdown if breakdown else ''}-{stamp(results[0]['window'])}" \
           f"-vs-{stamp(results[1]['window'])}.csv"
    return write(output_dir() / name, rows, fields)


def _top_rows(rows: list[dict], breakdown: str, limit: int = 10) -> list[str]:
    if len(rows) < 2:
        return []
    top = sorted(rows, key=lambda row: number(row.get("amount_spent")), reverse=True)[:limit]
    lines = ["", f"Top {len(top)} rows by amount_spent (all rows are in the file):",
             "| name | amount_spent | mobile_app_install | cost_per_install | app_custom_event_fb_mobile_purchase |",
             "|---|---|---|---|---|"]
    for row in top:
        label = " · ".join(str(row.get(k)) for k in ("name", breakdown, "date_start") if k and row.get(k))
        lines.append(f"| {label} | {format_float(number(row.get('amount_spent')))} | "
                     f"{format_float(number(row.get('mobile_app_install')))} | {row.get('cost_per_install', 'NA')} | "
                     f"{format_float(number(row.get('app_custom_event_fb_mobile_purchase')))} |")
    return lines


def _notes(results: list[dict]) -> list[str]:
    lines = []
    for r in results:
        label = f"{r['window'][0]} to {r['window'][1]}"
        lines += [f"CHECK FAILED ({label}): {p}" for p in r["problems"]]
        lines += [f"Note ({label}): {n}" for n in r["notes"]]
        late = not_final(r["window"])
        lines += [f"Note: {late}"] if late else []
    if not any(r["problems"] for r in results):
        lines.insert(0, "Checks: the rows add up to Meta's own total (spend, impressions, installs).")
    return [""] + lines
