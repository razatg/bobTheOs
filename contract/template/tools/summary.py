"""Total and average of a CSV's value column. Everything it needs is in this plugin: it imports nothing of Bob's."""

from __future__ import annotations

import csv
import datetime as dt
import json
from pathlib import Path


class SummaryError(ValueError):
    """The table or the period cannot be used; the message says why."""


def summarise(table: str, out: str, period: str = "") -> str:
    start, end = _period(period)
    rows = _rows(Path(table))
    values = [value for day, value in rows if (start is None or start <= day <= end)]
    if not values:
        raise SummaryError("no rows in that period")
    result = {"rows": len(values), "total": round(sum(values), 2), "average": round(sum(values) / len(values), 2),
              "period": period or "all"}
    Path(out).mkdir(parents=True, exist_ok=True)
    (Path(out) / "summary.json").write_text(json.dumps(result, indent=2))
    return (f"| rows | total | average |\n|---|---|---|\n"
            f"| {result['rows']} | {result['total']} | {result['average']} |")


def _period(period: str) -> tuple[dt.date | None, dt.date | None]:
    if not period:
        return None, None
    try:
        first, last = (dt.date.fromisoformat(part) for part in period.split(".."))
    except ValueError as exc:
        raise SummaryError("period must look like 2026-11-01..2026-11-30") from exc
    if first > last:
        raise SummaryError("the period starts after it ends")
    return first, last


def _rows(path: Path) -> list[tuple[dt.date, float]]:
    try:
        with path.open(newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or not {"date", "value"} <= set(reader.fieldnames):
                raise SummaryError("the CSV needs a date column and a value column")
            return [(dt.date.fromisoformat(row["date"]), float(row["value"])) for row in reader]
    except (OSError, ValueError) as exc:
        raise SummaryError(f"cannot read {path.name}: {exc}") from exc
