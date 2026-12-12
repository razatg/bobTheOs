"""Review recorded predictions; temporal association is not a causal verdict.

The kernel keeps the decision, the window and the verdict; the resource's plugin measures (package.yaml `metrics`):
`measure(evidence file, from, to, entity, metric, goal)` gives the observed value and how many rows it covered.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Callable

from .evidence import preserve
from .records import get, update

Measure = Callable[[Path, dt.date, dt.date, dict, str, str], "tuple[float | None, int]"]


def verdict(prediction: dict, observed: float | None, *, mature: bool,
            complete: bool, confounders: list[str]) -> str:
    if observed is None or not mature or not complete or confounders:
        return "inconclusive"
    direction = prediction["direction"]
    if direction == "range":
        supported = float(prediction["minimum"]) <= observed <= float(prediction["maximum"])
    elif direction == "higher":
        supported = observed > float(prediction["baseline"])
    else:
        supported = observed < float(prediction["baseline"])
    return "supported" if supported else "contradicted"


def review(root: Path, account: str, decision_id: str, source: str, *, on_date: dt.date, measure: Measure,
           maturity_days: int | None = None, confounders: list[str] | None = None,
           data_dir: Path | None = None) -> dict:
    decision = get(root, account, decision_id)
    execution = decision.get("execution")
    if not execution or not execution.get("executed_at"):
        raise ValueError("review requires the actual execution or recorded hold observation start")
    prediction = decision["prediction"]
    if maturity_days is None:
        maturity_days = int(prediction.get('maturity_days', 3))
    start = dt.date.fromisoformat(execution["executed_at"][:10]) + dt.timedelta(days=1)
    end = start + dt.timedelta(days=prediction["days"] - 1)
    item = preserve(root, account, source, {"review": decision_id, "from": str(start), "to": str(end)}, data_dir)
    goal = decision.get("primary_goal") or decision.get("settings", {}).get("primary_goal") or ""
    observed, rows = measure((root / source).resolve(), start, end, prediction.get("entity", {}),
                             prediction["metric"], goal)
    mature = on_date >= end + dt.timedelta(days=max(0, maturity_days))
    notes = confounders or []
    result = {"verdict": verdict(prediction, observed, mature=mature, complete=bool(rows) and execution.get("complete", True), confounders=notes),
              "observed": observed, "from": str(start), "to": str(end), "mature": mature,
              "confounders": notes, "evidence": item,
              "interpretation": "Observation against a prediction; not a causal claim."}
    update(root, account, decision_id, "review", result)
    return result
