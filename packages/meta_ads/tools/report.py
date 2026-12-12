"""Meta reports made the same way every time. The request is Meta's own `ads_get_ad_entities` request: default
fields per level and default arguments from reports.yaml (which may use the account's settings), plus any of
Meta's arguments the caller adds. What comes back is processed the same way whatever was asked: every page
fetched, nested answers unpacked into columns, numbers cleaned, ratios worked out from totals, the rows checked
against Meta's own total, and a CSV saved. Periods use Bob's date words (helpers/dates.py, Bob's own), so "last week" means
what it means for Google Ads. With two periods, the second is the comparison: what changed, why spend and each
funnel step moved, and which entities moved it.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml

if __package__:
    from .helpers.dates import resolve_period_dates, today
    from .helpers.errors import CommandError
    from .helpers.metrics import format_float, number, ratio
    from .helpers.settings import effective, parse_settings
else:  # run as a script from the plugin folder (tools/ on the path)
    from helpers.dates import resolve_period_dates, today
    from helpers.errors import CommandError
    from helpers.metrics import format_float, number, ratio
    from helpers.settings import effective, parse_settings

SPEC = yaml.safe_load(Path(__file__).with_name("reports.yaml").read_text())
SUMMED: list[str] = list(SPEC["summed"])
NOT_SUMMED: list[str] = list(SPEC["not_summed"])
LEVELS = tuple(SPEC["attributes"])
INCREMENTS = {"total": "all_days", "day": "1", "week": "7"}
MAX_PAGES = 50
NOT_FINAL_DAYS = 7          # when no row says its attribution window: conversions may arrive for up to 7 days
CHECK_TOLERANCE = 0.005     # rows may differ from Meta's total by rounding, never by more than 0.5%
DRIVERS = 5

Window = tuple[dt.date, dt.date]
Call = Callable[[str, dict], dict]


class ReportError(Exception):
    """A problem to tell the person in plain words."""


@dataclass(frozen=True)
class Ask:
    """One report request, the same for each period."""
    account: str
    level: str
    by: str = "total"
    breakdown: str = ""
    campaign: str = ""                                    # one or more campaign ids, comma separated
    extra: dict = field(default_factory=dict)             # Meta's own arguments, on top of Bob's defaults
    settings: dict = field(default_factory=dict)          # the account's settings (BOB_SETTINGS)

    def meta_request(self, window: Window) -> dict:
        return request(self.account, self.level, window, self.by, self.breakdown, self.campaign, self.extra,
                       self.settings)

    @property
    def filtered(self) -> bool:
        return bool(self.campaign) or bool({"filtering", "object_ids"} & set(self.extra))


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

def request(account: str, level: str, window: Window, by: str, breakdown: str, campaign: str,
            extra: dict | None = None, settings: dict | None = None) -> dict:
    """Meta's request: Bob's defaults (reports.yaml, with the account's settings filled in), the period and scope,
    then the caller's own Meta arguments on top. Extra `fields` are added to the defaults; any other argument
    replaces the default of the same name."""
    args = {"ad_account_id": account, "level": level, "fields": SPEC["attributes"][level] + SUMMED + NOT_SUMMED,
            "time_range": json.dumps({"since": window[0].isoformat(), "until": window[1].isoformat()}),
            "time_increment": INCREMENTS[by], "reporting_purpose": ["metric_lookup"],
            "include_additional_context": False, **defaults(settings or {})}
    if breakdown:
        args["breakdowns"] = [breakdown]
    ids = [part.strip() for part in campaign.split(",") if part.strip()]
    if ids and level == "campaign":
        args["object_ids"] = ids
    elif ids and level in ("adset", "ad"):
        args["filtering"] = [{"field": "campaign.id", "operator": "IN", "value": ids}]
    for key, value in (extra or {}).items():
        args[key] = list(dict.fromkeys(args["fields"] + list(value))) if key == "fields" else value
    return args


def defaults(settings: dict) -> dict:
    """reports.yaml `defaults`: Meta arguments sent with every report. "{settings.NAME}" is the account's setting;
    lists drop repeats (e.g. [default, "{settings.attribution_window}"] when the setting is `default`)."""
    def fill(value):
        if isinstance(value, list):
            return [item for item in dict.fromkeys(fill(item) for item in value) if item != ""]
        if isinstance(value, str):
            return re.sub(r"\{settings\.([a-z0-9_]+)\}", lambda m: str(settings.get(m.group(1), "")), value)
        return value
    return {key: fill(value) for key, value in (SPEC.get("defaults") or {}).items()}


def account_settings(environment: dict[str, str]) -> dict:
    """The account's settings as Bob hands them to the run (BOB_SETTINGS), over package.yaml's defaults."""
    problems: list[str] = []
    manifest = yaml.safe_load(Path(__file__).resolve().parents[1].joinpath("package.yaml").read_text())
    specs = parse_settings(manifest.get("resource_settings"), problems)
    try:
        given = json.loads(environment.get("BOB_SETTINGS") or "{}")
    except ValueError:
        given = {}
    return effective(specs, given if isinstance(given, dict) else {})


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
    """One Meta row as plain columns, whatever was asked for:
    - {"value": "542.84", "unit": "INR"} becomes 542.84 plus a currency column;
    - a list of values per attribution window ({"values": [{"attribution_windows": ["7d_click"], "value": "18"}]})
      becomes one column per window (results_7d_click), and its other plain parts columns of their own
      (results_indicator);
    - other structures (targeting, learning stage) stay readable as JSON; metrics become numbers."""
    out: dict = {}
    for key, value in row.items():
        _unpack(out, key, value)
    for metric in SUMMED + NOT_SUMMED:
        if metric in out:
            out[metric] = number(out[metric])
    for key in [k for k in out if WINDOWED.match(k)]:
        out[key] = number(out[key]) if _numeric(out[key]) else out[key]
    return out


WINDOWED = re.compile(r"^(results|cost_per_result)_(?!indicator$|conversion_type$)[a-z0-9_+]+$")


def _numeric(value: object) -> bool:
    try:
        float(str(value).replace(",", ""))
        return True
    except ValueError:
        return False


def _unpack(out: dict, key: str, value: object) -> None:
    if isinstance(value, dict) and isinstance(value.get("values"), list):
        for part, inner in value.items():
            if part != "values" and not isinstance(inner, (dict, list)):
                out[f"{key}_{part}"] = inner
        for entry in value["values"]:
            if isinstance(entry, dict) and entry.get("attribution_windows"):
                _unpack(out, f"{key}_{'+'.join(map(str, entry['attribution_windows']))}", entry.get("value"))
    elif isinstance(value, dict) and "value" in value:
        out[key] = value["value"]
        if value.get("unit"):
            out["currency"] = value["unit"]
    elif isinstance(value, (dict, list)):
        out[key] = json.dumps(value, ensure_ascii=False)
    else:
        out[key] = value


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


def attribution_days(rows: list[dict]) -> int:
    """The longest attribution window the rows say they use ("1d_view_1d_click" is 1, "7d_click" is 7)."""
    days = [int(n) for row in rows for n in re.findall(r"(\d+)d_", str(row.get("attribution_setting") or ""))]
    return max(days) if days else NOT_FINAL_DAYS


def not_final(window: Window, days: int = NOT_FINAL_DAYS) -> str | None:
    if window[1] >= today() - dt.timedelta(days=days):
        return (f"{window[0]} to {window[1]} ends within {days} day{'s' if days != 1 else ''} of today (the attribution window): "
                "conversions may still rise as Meta attributes them")
    return None


def results_by_event(rows: list[dict]) -> list[str]:
    """Per-window results added up for each optimisation event, never across events: one row per event."""
    windows_seen = list(dict.fromkeys(k for row in rows for k in row if WINDOWED.match(k) and k.startswith("results_")))
    if not windows_seen:
        return []
    events: dict[str, dict[str, float]] = {}
    for row in rows:
        event = str(row.get("results_indicator") or "no results from Meta (mixed events)").removeprefix("actions:")
        entry = events.setdefault(event, {"amount_spent": 0.0, **{w: 0.0 for w in windows_seen}})
        entry["amount_spent"] += number(row.get("amount_spent"))
        for column in windows_seen:
            entry[column] += number(row.get(column))
    head = " | ".join(f"{c} | cost per {c.removeprefix('results_')}" for c in windows_seen)
    lines = ["", "Results by optimisation event (each ad set's own event; events are never added together):",
             f"| event | amount_spent | {head} |", "|" + "---|" * (2 + 2 * len(windows_seen))]
    for event, entry in sorted(events.items(), key=lambda item: -item[1]["amount_spent"]):
        if not any(entry.values()):
            continue          # entities that didn't deliver: no spend, no results
        cells = " | ".join(f"{format_float(entry[c])} | {ratio(entry['amount_spent'], entry[c])}" for c in windows_seen)
        lines.append(f"| {event} | {format_float(entry['amount_spent'])} | {cells} |")
    return lines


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
               vs: str = "", by: str = "total", breakdown: str = "", campaign: str = "",
               extra: dict | None = None, settings: dict | None = None) -> str:
    """Fetch, check and save one report (two with a comparison); return the summary to print."""
    _validate(account, level, by, breakdown)
    if not isinstance(extra or {}, dict):
        raise ReportError("--args must be a JSON object of Meta's own arguments")
    ask = Ask(account.strip().removeprefix("act_"), level, by, breakdown, campaign, dict(extra or {}),
              dict(settings or {}))
    results = [_period(call, ask, window) for window in windows(period, start, end, vs)]
    lines = [_title(ask, results)]
    lines += [f"- {label}: {r['window'][0]} to {r['window'][1]}, {len(r['rows'])} rows → {r['file']}"
              for label, r in zip(("now", "before"), results)]
    lines += _totals_table(results)
    lines += results_by_event(results[0]["rows"])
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


def _period(call: Call, ask: Ask, window: Window) -> dict:
    meta_request = ask.meta_request(window)
    rows, notes = fetch(call, meta_request)
    rows, unnamed = keep(rows, ask.level)
    for row in rows:
        row.update(derived(row))
    reference, problems, more = _reference(call, ask, window, rows)
    missing = sum(1 for row in rows if str(row.get("results")).startswith("Not available"))
    if missing:
        more.append(f"Meta gave no results for {missing} rows" + (": per-window results come at adset or ad level"
                    if ask.level in ("campaign", "ad_account") else ""))
    name = f"meta-report-{ask.level}{'-' + ask.breakdown if ask.breakdown else ''}-{ask.by}-{stamp(window)}.csv"
    file = write(output_dir() / name, rows, columns(rows, ask.level, ask.breakdown))
    return {"window": window, "rows": rows, "notes": notes + unnamed + more, "problems": problems or [],
            "checked": problems is not None, "file": file,
            "totals": totals(rows), "reference": reference, "request": meta_request,
            "currency": next((row["currency"] for row in rows if row.get("currency")), "")}


def _reference(call: Call, ask: Ask, window: Window, rows: list[dict]) -> tuple[dict, list[str] | None, list[str]]:
    """Meta's own total for the same period and scope, and the rows checked against it: (total, problems or None
    when there was nothing to check against, notes).
    The total comes from the account, or from the campaigns when the report is narrowed to some."""
    level = "campaign" if ask.filtered else "ad_account"
    if ask.level == level and not ask.breakdown and ask.by == "total":
        return (rows[0] if len(rows) == 1 else {}), [], []
    scope = {key: value for key, value in ask.extra.items() if key in ("filtering", "object_ids")}
    try:
        found, notes = fetch(call, request(ask.account, level, window, "total", "", ask.campaign, scope))
    except ReportError as exc:
        return {}, None, [f"couldn't check the rows against Meta's own total: {exc}"]
    if not found:
        return {}, ["Meta returned no total to check the rows against"], notes
    total = {**totals(found), **(found[0] if len(found) == 1 else {})}
    return total, check(rows, total), notes


def _title(ask: Ask, results: list[dict]) -> str:
    scope = f"campaigns {ask.campaign}" if ask.campaign else f"account {ask.account}"
    split = f" by {ask.breakdown}" if ask.breakdown else ""
    currency = results[0]["currency"] or "account currency"
    rows = results[0]["rows"]
    seen = sorted({str(r["attribution_setting"]) for r in rows if r.get("attribution_setting")})
    asked = results[0]["request"].get("action_attribution_windows")
    attribution = (f" Conversion columns use each entity's own attribution setting ({', '.join(seen) or 'not shown'})"
                   + (f"; results_<window> columns use the windows asked: {', '.join(asked)}." if asked else "."))
    return f"Meta report: {ask.level}{split}, {ask.by}, {scope}, amounts in {currency}. Meta's field names.{attribution}"


def _totals_table(results: list[dict]) -> list[str]:
    values = []
    for r in results:
        merged = {**r["totals"], **{m: number(r["reference"][m]) for m in NOT_SUMMED if m in r["reference"]}}
        values.append({**{k: format_float(v) for k, v in merged.items()}, **derived(r["totals"])})
    names = SUMMED + [m for m in NOT_SUMMED if m in results[0]["reference"]] + list(SPEC["derived"])
    if len(values) == 1:
        return ["", "| total | value |", "|---|---|"] + [f"| {n} | {values[0].get(n, 'NA')} |" for n in names]
    lines = ["", "| total | now | before | change |", "|---|---|---|---|"]
    for n in names:
        now, before = values[0].get(n, "NA"), values[1].get(n, "NA")
        lines.append(f"| {n} | {now} | {before} | {_pct(number(now), number(before))} |")
    return lines + ["(reach and frequency, when shown, are Meta's own totals for the period, never added up)"]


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
        late = not_final(r["window"], attribution_days(r["rows"]))
        lines += [f"Note: {late}"] if late else []
    if all(r["checked"] and not r["problems"] for r in results):
        lines.insert(0, "Checks: the rows add up to Meta's own total (spend, impressions, installs).")
    return [""] + lines
