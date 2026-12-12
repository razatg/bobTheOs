"""`analysis <step> --request JSON`: Google Ads' side of Bob's analysis tools (bob_data_catalog, bob_prepare_data,
bob_analyze, bob_materialize_exploration, bob_verify_exploration, bob_publish_result, bob_record_decision).

Each step is one run in the plugin's sandbox and prints one JSON object. Prepared datasets and results are kept as
files in the account's data folder (analysis/handles), so a later step finds what an earlier one made.

`metric-values`: the observed values of a decision's predicted metrics over an evidence file, for Bob's decision
review.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict
from pathlib import Path

from ..performance.adhoc import (
    DATASETS,
    MAX_PREVIEW_ROWS,
    AnalysisError,
    AnalysisResult,
    PreparedDataset,
    catalog,
    run_analysis,
)
from ..performance.adhoc_data import prepare_dataset, publish_result, selected_account
from ..performance.exploration import verify_result
from ..platform.core import STATE_ROOT
from ..platform.metrics import derive_metrics, number
from ..platform.presentation import read_csv

OBSOLETE_ADHOC_DATASETS = {"adgroup_network_period"}
KEEP_HANDLES_DAYS = 2
HANDLE = re.compile(r"(dataset|result)-[0-9a-f]{32}")
METRIC_KEYS = ("impressions", "clicks", "cost", "installs", "in_app_conversions")


def analysis(args) -> None:
    request = json.loads(args.request or "{}")
    try:
        answer = STEPS[args.step](request, args)
    except AnalysisError as exc:
        answer = {"ok": False, "error": {"code": "ANALYSIS_FAILED", "message": _clean(exc)}}
    print(json.dumps(answer, allow_nan=False, default=str))


def _catalog(request: dict, args) -> dict:
    return catalog()


def _prepare(request: dict, args) -> dict:
    dataset = str(request.get("dataset", ""))
    if dataset in OBSOLETE_ADHOC_DATASETS:
        return _error("DATASET_UNAVAILABLE", "This ad-group dataset is unavailable for ad-hoc analysis; use the "
                                             "registered primary-conversion dataset.")
    handle = f"dataset-{uuid.uuid4().hex}"
    try:
        prepared, response = prepare_dataset(dataset, str(request.get("from_date", "")), str(request.get("to_date", "")),
                                             str(request.get("reason", "")), str(request.get("question", "")), handle,
                                             allow_local=True)
    except AnalysisError as exc:
        return _error("DATA_PREPARATION_FAILED", exc)
    _save(handle, {"prepared": asdict(prepared)})
    return response


def _analyze(request: dict, args) -> dict:
    handle = f"result-{uuid.uuid4().hex}"
    sources = dict(request.get("sources") or {})
    try:
        result = run_analysis(str(request.get("analysis_name", "")), _sources(sources),
                              list(request.get("operations") or []), str(request.get("final_table", "")), handle)
    except AnalysisError as exc:
        return _error("ANALYSIS_VALIDATION_FAILED", exc)
    method = {"sources": sources, "operations": request.get("operations") or [],
              "final_table": request.get("final_table", "")}
    _save(handle, {"result": asdict(result), "method": method})
    return _shown(result)


def _materialize(request: dict, args) -> dict:
    """The prepared rows of each source as a JSON file in the data folder (a run's printed output is capped); Bob
    copies them into the conversation's exploration folder."""
    try:
        sources = _sources(dict(request.get("sources") or {}))
    except AnalysisError as exc:
        return _error("EXPLORATION_MATERIALIZATION_FAILED", exc)
    folder = _handles() / f"tables-{uuid.uuid4().hex}"
    folder.mkdir(parents=True)
    files = {}
    for index, (alias, source) in enumerate(sources.items()):
        target = folder / f"{index}.json"
        target.write_text(json.dumps(list(source.rows), allow_nan=False, default=str), encoding="utf-8")
        files[alias] = str(target.relative_to(STATE_ROOT))
    return {"table_files": files, "rows": {alias: len(source.rows) for alias, source in sources.items()}}


def _verify(request: dict, args) -> dict:
    handle = f"result-{uuid.uuid4().hex}"
    sources = dict(request.get("sources") or {})
    try:
        result, sanity = verify_result(str(request.get("analysis_name", "")), _sources(sources),
                                       Path(args.code).read_text(encoding="utf-8"), Path(args.result),
                                       str(request.get("method_summary", "")), handle)
    except (AnalysisError, OSError) as exc:
        return _error("EXPLORATION_VALIDATION_FAILED", exc)
    method = {"sources": sources, "exploration_code": request.get("code_file", ""),
              "result_file": request.get("result_file", ""), "method_summary": request.get("method_summary", "")}
    _save(handle, {"result": asdict(result), "method": method})
    return {**_shown(result), "sanity": sanity,
            "disclaimer": "Custom exploratory analysis over verified selected-account data; review its assumptions "
                          "before acting."}


def _publish(request: dict, args) -> dict:
    saved = _load(str(request.get("result_handle", "")), "result")
    result = _result(saved["result"])
    return publish_result(result, str(request.get("title", "")), str(request.get("output_format", "")))


def _evidence(request: dict, args) -> dict:
    """Each cited result with its inputs and method, as a file in the account's data folder, for Bob to record with
    the decision; and the account's goals the decision defaults to."""
    account, profile = selected_account(allow_local=True)
    handles = [str(handle) for handle in request.get("result_handles") or []]
    directory = STATE_ROOT / "data" / "processed" / account / "analysis"
    directory.mkdir(parents=True, exist_ok=True)
    evidence = []
    for handle in handles:
        saved = _load(handle, "result")
        method = saved.get("method") or {}
        sources = {alias: asdict(source) for alias, source in _sources(method.get("sources") or {}).items()}
        target = directory / f"{handle}.json"
        target.write_text(json.dumps({"result": saved["result"], "inputs": sources, "method": method},
                                     allow_nan=False))
        evidence.append({"source": str(target.relative_to(STATE_ROOT)), "operation": method})
    return {"evidence": evidence, "goals": profile.get("goals", {}),
            "primary_goal": profile.get("primary_goal", "in_app_conversions")}


STEPS = {"catalog": _catalog, "prepare": _prepare, "analyze": _analyze, "materialize": _materialize,
         "verify": _verify, "publish": _publish, "evidence": _evidence}


def metric_values(args) -> None:
    """The decision's metrics over the rows of one processed file covering exactly --from..--to, for the entity it
    names: totals of the additive metrics, ratios derived from those totals. None where there is nothing to
    measure."""
    account = re.sub(r"\D", "", os.environ.get("BOB_RESOURCE_ID", ""))
    path = Path(args.rows)
    if f"{account}_{args.from_date}_{args.to_date}" not in path.name:
        raise SystemExit("review evidence must cover the exact execution-relative observation window")
    rows = read_csv(path)
    if any(str(row.get("customer_id", account)).replace("-", "") != account for row in rows):
        raise SystemExit("review evidence contains another account")
    entity = json.loads(args.entity or "{}")
    selected = [row for row in rows if all(str(row.get(k, "")) == str(v) for k, v in entity.items())]
    totals = {key: sum(number(row.get(key)) for row in selected) for key in METRIC_KEYS}
    derived = derive_metrics(totals, args.goal or "in_app_conversions")
    values = {}
    for metric in [name for name in args.metrics.split(",") if name]:
        value = totals.get(metric) if metric in totals else derived.get(metric)
        values[metric] = float(value) if value not in (None, "NA", "") and selected else None
    print(json.dumps({"values": values, "rows": len(selected)}))


def _shown(result: AnalysisResult) -> dict:
    return {
        "analysis_marker": {"type": "custom_analysis", "analysis_name": result.analysis_name},
        "result_handle": result.handle,
        "method_summary": result.method_summary,
        "columns": list(result.columns),
        "row_count": len(result.rows),
        "preview": list(result.rows[:MAX_PREVIEW_ROWS]),
        "preview_truncated": len(result.rows) > MAX_PREVIEW_ROWS,
    }


def _sources(sources: dict) -> dict[str, PreparedDataset]:
    resolved = {}
    for alias, handle in sources.items():
        if not str(alias).strip():
            raise AnalysisError("analysis references an unknown dataset handle")
        saved = _load(str(handle), "prepared")["prepared"]
        resolved[alias] = PreparedDataset(saved["handle"], DATASETS[saved["spec"]["name"]], saved["start"],
                                          saved["end"], saved["primary_goal"], tuple(saved["rows"]))
    return resolved


def _result(saved: dict) -> AnalysisResult:
    return AnalysisResult(saved["handle"], saved["analysis_name"], saved["method_summary"], tuple(saved["columns"]),
                          tuple(saved["rows"]))


def _handles() -> Path:
    return STATE_ROOT / "analysis" / "handles"


def _save(handle: str, value: dict) -> None:
    folder = _handles()
    folder.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - KEEP_HANDLES_DAYS * 86400
    for old in folder.iterdir():
        if old.stat().st_mtime < cutoff:
            shutil.rmtree(old) if old.is_dir() else old.unlink(missing_ok=True)
    (folder / f"{handle}.json").write_text(json.dumps(value, allow_nan=False, default=str))


def _load(handle: str, kind: str) -> dict:
    path = _handles() / f"{handle}.json"
    if not HANDLE.fullmatch(handle) or not path.is_file():
        raise AnalysisError("unknown or expired result handle" if kind == "result"
                            else "analysis references an unknown dataset handle")
    saved = json.loads(path.read_text())
    if kind not in saved:
        raise AnalysisError("analysis references an unknown dataset handle")
    return saved


def _error(code: str, message: object) -> dict:
    return {"ok": False, "error": {"code": code, "message": _clean(message)}}


def _clean(message: object) -> str:
    return re.sub(r"(?:/[^\s:]+)+", "[internal path]", str(message)).strip()[:600]
