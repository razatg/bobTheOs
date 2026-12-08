"""Apply an approved bid/budget proposal: target CPA and daily budget changes, campaign by campaign.

Each campaign's change is checked against its current settings first (guards.validate_plan); a held campaign
never blocks the others. A retry sends only the fields that were held, failed or never sent.
"""

from __future__ import annotations

import datetime as dt

from .guards import read_live_state, validate_plan
from .main import Report, summary_table

RETRY = {"error", "not_sent", "held"}


def apply(client, plan: dict, profile: dict, report: Report) -> tuple[list[dict], bool, str]:
    account = profile["google_ads_customer_id"]
    retry = _retry_fields(plan.get("apply_results") or [])
    today = dt.date.today()
    live = read_live_state(client, account, today, int(profile.get("bid_budget_cooldown_days", 14)))
    pending = dict(plan)
    if retry is not None:
        pending["changes"] = [change for change in plan["changes"]
                              if any(cid == str(change["campaign_id"]) for cid, _ in retry)]
    verdicts = validate_plan(pending, profile, live, on_date=today, permission="read_write",
                             applied_today=sum(state.last_change == today for state in live.values()))
    denied = {verdict.campaign_id: verdict for verdict in verdicts if not verdict.allowed}
    results = list(_receipts(plan, pending["changes"], denied, retry).values())
    report.write(results)
    campaign_service = client.get_service("CampaignService")
    budget_service = client.get_service("CampaignBudgetService")
    bids, budgets = _operations(client, account, pending["changes"], denied, retry, campaign_service, budget_service)
    for operations, mutate in ((bids, campaign_service.mutate_campaigns),
                               (budgets, budget_service.mutate_campaign_budgets)):
        if not operations:
            continue
        results = _mutate_checkpointed(mutate, account, operations, results, report, client)
        if any(receipt["status"] == "pending" for receipt in results):
            break
    complete = all(receipt["status"] == "ok" for receipt in results)
    return results, complete, summary_table(results, ("campaign", "campaign_id", "field", "value"))


def _retry_fields(prior: list[dict]) -> set[tuple[str, str]] | None:
    """The (campaign, field) pairs to send again; None on a first attempt."""
    if not prior:
        return None
    if any(not receipt.get("campaign_id") for receipt in prior):
        raise ValueError("earlier receipts lack campaign identities; reconcile before retrying")
    return {(str(r["campaign_id"]), r["field"]) for r in prior if r.get("status") in RETRY}


def _fields(change: dict) -> list[str]:
    action = str(change.get("action", ""))
    return (["target_cpa"] if "bid" in action else []) + (["daily_budget"] if "budget" in action else [])


def _receipts(plan: dict, changes: list[dict], denied: dict, retry) -> dict[tuple[str, str], dict]:
    receipts = {(str(r["campaign_id"]), r["field"]): dict(r) for r in plan.get("apply_results") or []}
    for change in changes:
        cid = str(change["campaign_id"])
        for field in _fields(change) or ["proposal"]:
            if retry is not None and (cid, field) not in retry:
                continue
            receipt = {"campaign": change.get("campaign_name", cid), "campaign_id": cid, "field": field,
                       "value": change.get("proposed_" + field), "status": "held" if cid in denied else "not_sent"}
            if cid in denied:
                receipt["error"] = "; ".join(denied[cid].reasons)
            receipts[cid, field] = receipt
    return receipts


def _wanted(retry, cid: str, field: str) -> bool:
    return retry is None or (cid, field) in retry


def _operations(client, account: str, changes: list[dict], denied: dict, retry, campaign_service,
                budget_service) -> tuple[list, list]:
    from google.protobuf.field_mask_pb2 import FieldMask  # type: ignore

    bids, budgets = [], []
    for change in changes:
        cid, name, action = str(change["campaign_id"]), change.get("campaign_name", str(change["campaign_id"])), \
            change["action"]
        if cid in denied:
            continue
        if "bid" in action and change.get("proposed_target_cpa") and _wanted(retry, cid, "target_cpa"):
            op = client.get_type("CampaignOperation")
            op.update.resource_name = campaign_service.campaign_path(account, cid)
            op.update.target_cpa.target_cpa_micros = int(float(change["proposed_target_cpa"]) * 1_000_000)
            mask = FieldMask()
            mask.paths.append("target_cpa.target_cpa_micros")
            op.update_mask.CopyFrom(mask)
            bids.append((name, cid, "target_cpa", change["proposed_target_cpa"], op))
        if "budget" in action and change.get("proposed_daily_budget") and change.get("campaign_budget_id") \
                and _wanted(retry, cid, "daily_budget"):
            op = client.get_type("CampaignBudgetOperation")
            op.update.resource_name = budget_service.campaign_budget_path(account, str(change["campaign_budget_id"]))
            amount = float(change["proposed_daily_budget"])
            op.update.amount_micros = int(round(amount * 1_000_000))
            mask = FieldMask()
            mask.paths.append("amount_micros")
            op.update_mask.CopyFrom(mask)
            budgets.append((name, cid, "daily_budget", amount, op))
    return bids, budgets


def _mutate_checkpointed(mutate, account: str, operations: list, prior: list[dict], report: Report,
                         client) -> list[dict]:
    """Report intent before the request; an ambiguous response stays pending, which Bob records as unknown."""
    keys = {(cid, field) for _, cid, field, _, _ in operations}
    kept = [receipt for receipt in prior if (receipt.get("campaign_id"), receipt.get("field")) not in keys]
    pending = [{"campaign": name, "campaign_id": cid, "field": field, "value": value, "status": "pending"}
               for name, cid, field, value, _ in operations]
    report.write(kept + pending)
    try:
        response = mutate(request={"customer_id": account, "operations": [op for *_, op in operations],
                                   "partial_failure": True})
        _record(response, operations, pending, client)
    except Exception as exc:   # anything not proven sent or rejected stays pending
        rejected = _rejected(exc)
        for receipt in pending:
            receipt.update(status="error" if rejected else "pending", error=str(exc))
    receipts = kept + pending
    report.write(receipts)
    return receipts


def _record(response, operations: list, pending: list[dict], client) -> None:
    returned = list(response.results)
    if len(returned) != len(operations):
        raise ValueError("mutation result count did not match the request")
    failures = _partial_failures(response, len(operations), client)
    for index, (receipt, result, (*_, operation)) in enumerate(zip(pending, returned, operations)):
        if index in failures:
            receipt.update(status="error", error="; ".join(failures[index]))
            continue
        if result.resource_name != operation.update.resource_name:
            raise ValueError("mutation resource did not match the request")
        receipt.update(status="ok", resource=result.resource_name,
                       executed_at=dt.datetime.now(dt.timezone.utc).isoformat())


def _partial_failures(response, count: int, client) -> dict[int, list[str]]:
    status = getattr(response, "partial_failure_error", None)
    if not status or not int(status.code):
        return {}
    if not status.details:
        raise ValueError("partial failure could not be mapped; reconcile live state")
    failure_type = type(client.get_type("GoogleAdsFailure"))
    failures: dict[int, list[str]] = {}
    for detail in status.details:
        failure = (failure_type.deserialize(detail.value) if hasattr(failure_type, "deserialize")
                   else failure_type.FromString(detail.value))
        for error in failure.errors:
            indexes = [int(e.index) for e in error.location.field_path_elements if e.field_name == "operations"]
            if not indexes or not 0 <= indexes[0] < count:
                raise ValueError("partial failure lacks an operation identity; reconcile live state")
            failures.setdefault(indexes[0], []).append(str(error.message))
    if not failures:
        raise ValueError("partial failure has no operation details; reconcile live state")
    return failures


def _rejected(exc: Exception) -> bool:
    try:
        from google.ads.googleads.errors import GoogleAdsException  # type: ignore
    except ImportError:
        return False
    return isinstance(exc, GoogleAdsException)
