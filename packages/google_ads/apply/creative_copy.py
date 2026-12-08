"""Apply an approved creative-copy proposal: replace or remove text assets in app ads.

Every change is checked against the live ad (exact ad, ad group, campaign, current text, limits, duplicates);
a change that fails a check is held back without blocking the others. Google validates the batch first
(validate_only); only the operations it accepts are sent. A retry skips changes already live.
"""

from __future__ import annotations

from collections import defaultdict

from .main import ApplyError, Report, done, summary_table
from .rules import refresh_copy_evidence, validate_copy

LIMITS = {"HEADLINE": 30, "DESCRIPTION": 90}
ACTIONS = ("replace", "pause")
SELECT = ("SELECT campaign.id, ad_group.id, ad_group_ad.resource_name, ad_group_ad.ad.id, ad_group_ad.status,"
          " ad_group_ad.ad.app_ad.headlines, ad_group_ad.ad.app_ad.descriptions FROM ad_group_ad")


def apply(client, plan: dict, profile: dict, report: Report) -> tuple[list[dict], bool, str]:
    account = profile["google_ads_customer_id"]
    actionable = _actionable(plan)
    if not actionable:
        raise ApplyError("no change in the proposal is waiting to go live")
    refresh_copy_evidence(client, account, plan, profile)
    excluded = tuple(str(item) for item in profile.get("goals", {}).get("excluded_entities", []))
    service = client.get_service("GoogleAdsService")
    rows, failures = _live_ads(service, account, actionable)
    by_ad = _checked(actionable, rows, excluded, failures)
    operations, contexts = _operations(client, account, by_ad, rows, failures)
    receipts = _receipts(plan, actionable, {}, failures)
    if operations:
        accepted = _validated(client, service, account, operations, contexts, failures)
        receipts = _send(client, service, account, accepted, plan, actionable, failures, report)
    live = done(receipts, "change_index")
    complete = all(str(index) in live or change.get("apply_status") == "applied"
                   for index, change in enumerate(plan["changes"], 1) if change.get("action") in ACTIONS)
    return receipts, complete, summary_table(receipts, ("campaign", "field_type", "asset_id", "ad_id"))


def _actionable(plan: dict) -> list[tuple[int, dict]]:
    """(change index, change) for each change not yet live; replacements must have valid new text."""
    live = done(plan.get("apply_results") or [], "change_index")
    found, invalid = [], []
    for index, change in enumerate(plan.get("changes") or [], 1):
        if change.get("action") not in ACTIONS or str(index) in live or change.get("apply_status") == "applied":
            continue
        text = str(change.get("suggested_text") or "")
        limit = LIMITS.get(str(change.get("field_type", "")), 90)
        if change["action"] == "replace" and not 1 <= len(text) <= limit:
            invalid.append(f"#{index} has {len(text)} characters (1-{limit} allowed)")
        found.append((index, change))
    if invalid:
        raise ApplyError("fix the proposed text and approve it again: " + "; ".join(invalid))
    return found


def _remember(rows: dict, row) -> None:
    rows[str(row.ad_group_ad.ad.id)] = {"ad": row.ad_group_ad, "ad_group_id": str(row.ad_group.id),
                                        "campaign_id": str(row.campaign.id)}


def _live_ads(service, account: str, actionable: list[tuple[int, dict]]) -> tuple[dict, dict[int, str]]:
    """The live ads the changes target, by ad id. Older proposals without an ad id resolve only when their
    current text identifies exactly one live ad in the stated ad group."""
    rows: dict[str, dict] = {}
    failures: dict[int, str] = {}
    exact = sorted({str(c.get("ad_id", "")) for _, c in actionable if str(c.get("ad_id", "")).isdigit()})
    if exact:
        query = f"{SELECT} WHERE ad_group_ad.ad.id IN ({', '.join(exact)}) AND ad_group_ad.status != 'REMOVED'"
        for row in _search(service, account, query, "the target ads"):
            _remember(rows, row)
    by_group: dict[str, list] = {}
    for index, change in actionable:
        if not str(change.get("ad_id", "")).isdigit():
            _resolve_legacy(service, account, index, change, rows, by_group, failures)
    return rows, failures


def _resolve_legacy(service, account: str, index: int, change: dict, rows: dict, by_group: dict,
                    failures: dict[int, str]) -> None:
    group = str(change.get("ad_group_id", ""))
    if not group.isdigit():
        failures[index] = f"asset {change.get('asset_id', '')}: invalid ad group ID"
        return
    if group not in by_group:
        query = f"{SELECT} WHERE ad_group.id = {group} AND ad_group_ad.status != 'REMOVED'"
        found = list(_search(service, account, query, f"ad group {group}"))
        by_group[group] = [row.ad_group_ad for row in found]
        for row in found:
            _remember(rows, row)
    current = str(change.get("current_text", ""))
    candidates = [ad for ad in by_group[group] if any(a.text == current for a in _assets(ad, change))]
    if len(candidates) != 1:
        failures[index] = f"asset {change.get('asset_id', '')}: expected one live target ad, found {len(candidates)}"
        return
    change["ad_id"] = str(candidates[0].ad.id)
    rows[change["ad_id"]].update(ad=candidates[0], ad_group_id=group)


def _assets(ad, change: dict) -> list:
    return ad.ad.app_ad.headlines if change.get("field_type") == "HEADLINE" else ad.ad.app_ad.descriptions


def _search(service, account: str, query: str, what: str) -> list:
    try:
        return list(service.search(customer_id=account, query=query))
    except Exception as exc:
        raise ApplyError(f"could not read {what}: {exc}") from None


def _row_errors(change: dict, rows: dict, excluded: tuple[str, ...]) -> list[str]:
    ad_id, group = str(change.get("ad_id", "")), str(change.get("ad_group_id", ""))
    field, action = str(change.get("field_type", "")), str(change.get("action", ""))
    current, proposed = str(change.get("current_text", "")), str(change.get("suggested_text") or "")
    errors = list(validate_copy(proposed, field, protected_terms=tuple(change.get("protected_terms", [])),
                                existing_good=tuple(change.get("existing_good", [])))) if action == "replace" else []
    errors += _target_errors(change, rows.get(ad_id) if ad_id.isdigit() else None, ad_id, group, excluded)
    if field not in LIMITS:
        errors.append(f"unsupported field type {field or 'missing'}")
    if not current:
        errors.append("current text is missing")
    if action == "replace" and proposed == current:
        errors.append("proposed text is unchanged")
    return errors


def _target_errors(change: dict, target: dict | None, ad_id: str, group: str, excluded: tuple[str, ...]) -> list[str]:
    if target is None:
        return [f"target ad {ad_id or 'missing'} was not found"]
    if target["ad_group_id"] != group:
        return [f"target ad is not in ad group {group}"]
    if target["campaign_id"] in excluded:
        return ["live campaign is excluded by account rules"]
    if change.get("campaign_id") and str(change["campaign_id"]) != target["campaign_id"]:
        return ["campaign identity does not match the live ad"]
    if target["ad"].status.name != "ENABLED":
        return ["target ad is no longer enabled"]
    return []


def _checked(actionable: list[tuple[int, dict]], rows: dict, excluded: tuple[str, ...],
             failures: dict[int, str]) -> dict[str, list[tuple[int, dict]]]:
    """The changes that pass every check, grouped by ad; the others go into failures."""
    by_ad: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for index, change in actionable:
        if index in failures:
            continue
        errors = _row_errors(change, rows, excluded)
        if errors:
            failures[index] = f"asset {change.get('asset_id', '')}: " + "; ".join(errors)
            continue
        by_ad[str(change["ad_id"])].append((index, change))
    return by_ad


def _edited(ad_id: str, row_ad, changes: list[tuple[int, dict]]) -> tuple[list[str], list[str], set[str], list, list]:
    """The ad's text after the changes, which fields changed, each change's result and any errors."""
    headlines = [asset.text for asset in row_ad.ad.app_ad.headlines]
    descriptions = [asset.text for asset in row_ad.ad.app_ad.descriptions]
    fields, results, errors = set(), [], []
    for index, change in changes:
        values = headlines if change.get("field_type") == "HEADLINE" else descriptions
        current = str(change.get("current_text", ""))
        if current not in values:
            errors.append(f"asset {change.get('asset_id', '')}: current text is not present in target ad {ad_id}")
            continue
        position = values.index(current)
        if change.get("action") == "replace":
            values[position] = str(change.get("suggested_text"))
        else:
            values.pop(position)
        fields.add("app_ad.headlines" if change.get("field_type") == "HEADLINE" else "app_ad.descriptions")
        results.append(_result(index, change, ad_id, "replaced" if change.get("action") == "replace" else "paused"))
    return headlines, descriptions, fields, results, errors + _shape_errors(ad_id, headlines, descriptions)


def _result(index: int, change: dict, ad_id: str, status: str) -> dict:
    result = {"change_index": index, "campaign": change.get("campaign_name", ""), "asset_id": change.get("asset_id", ""),
              "field_type": change.get("field_type", ""), "ad_id": ad_id, "status": status}
    if status == "replaced":
        result["suggested_text"] = change.get("suggested_text")
    return result


def _shape_errors(ad_id: str, headlines: list[str], descriptions: list[str]) -> list[str]:
    errors = []
    for label, values in (("headline", headlines), ("description", descriptions)):
        if not 1 <= len(values) <= 5:
            errors.append(f"ad {ad_id}: resulting {label} count {len(values)} is outside 1-5")
        keys = [" ".join(str(text).split()).casefold() for text in values]
        duplicate = next((text for text, key in zip(values, keys) if keys.count(key) > 1), None)
        if duplicate is not None:
            errors.append(f"ad {ad_id}: resulting {label}s contain duplicate text: {duplicate!r}")
    return errors


def _operations(client, account: str, by_ad: dict, rows: dict, failures: dict[int, str]) -> tuple[list, list]:
    from google.protobuf.field_mask_pb2 import FieldMask  # type: ignore

    ad_service = client.get_service("AdService")
    operations, contexts = [], []
    for ad_id, changes in by_ad.items():
        headlines, descriptions, fields, results, errors = _edited(ad_id, rows[ad_id]["ad"], changes)
        if errors:
            for index, _ in changes:
                failures.setdefault(index, "; ".join(errors))
            continue
        if not fields:
            continue
        operation = client.get_type("AdOperation")
        operation.update.resource_name = ad_service.ad_path(account, ad_id)
        for target, texts in ((operation.update.app_ad.headlines, headlines),
                              (operation.update.app_ad.descriptions, descriptions)):
            for text in texts:
                asset = client.get_type("AdTextAsset")
                asset.text = text
                target.append(asset)
        mask = FieldMask()
        mask.paths.extend(sorted(fields))
        operation.update_mask.CopyFrom(mask)
        operations.append(operation)
        contexts.append(results)
    return operations, contexts


def _request(client, account: str, operations: list, *, validate_only: bool):
    request = client.get_type("MutateGoogleAdsRequest")
    request.customer_id = account
    for ad_operation in operations:
        wrapped = client.get_type("MutateOperation")
        wrapped.ad_operation = ad_operation
        request.mutate_operations.append(wrapped)
    request.partial_failure = True
    request.validate_only = validate_only
    return request


def _validated(client, service, account: str, operations: list, contexts: list,
               failures: dict[int, str]) -> list[tuple[object, list[dict]]]:
    """The operations Google accepts in a validate-only request; nothing is changed by it."""
    try:
        response = service.mutate(request=_request(client, account, operations, validate_only=True))
    except Exception as exc:
        raise ApplyError(f"Google Ads validation failed: {_error_text(exc)}") from None
    rejected, unmapped = _operation_errors(client, response)
    if unmapped:
        raise ApplyError("Google Ads validation returned an unmapped error: " + "; ".join(unmapped))
    accepted = []
    for position, (operation, results) in enumerate(zip(operations, contexts)):
        if position in rejected:
            for result in results:
                failures[result["change_index"]] = rejected[position]
        else:
            accepted.append((operation, results))
    return accepted


def _send(client, service, account: str, accepted: list, plan: dict, actionable: list,
          failures: dict[int, str], report: Report) -> list[dict]:
    """Send the accepted operations, reporting them pending first; an unclear response leaves them pending."""
    sending = {result["change_index"]: dict(result, status="pending") for _, results in accepted for result in results}
    report.write(_receipts(plan, actionable, sending, failures))
    if not accepted:
        return _receipts(plan, actionable, {}, failures)
    try:
        response = service.mutate(request=_request(client, account, [op for op, _ in accepted], validate_only=False))
        rejected, unmapped = _operation_errors(client, response)
    except Exception as exc:
        rejected, unmapped = {}, [_error_text(exc)]
    if unmapped:
        for receipt in sending.values():
            receipt["error"] = "Google Ads gave no clear answer; check the ad: " + "; ".join(unmapped)
        return _receipts(plan, actionable, sending, failures)
    live = {}
    for position, (_, results) in enumerate(accepted):
        for result in results:
            if position in rejected:
                failures[result["change_index"]] = rejected[position]
            else:
                live[result["change_index"]] = result
    return _receipts(plan, actionable, live, failures)


def _receipts(plan: dict, actionable: list[tuple[int, dict]], outcomes: dict[int, dict],
              failures: dict[int, str]) -> list[dict]:
    """Every change's receipt: earlier ones kept, this attempt's outcome over them."""
    receipts = {int(r["change_index"]): r for r in plan.get("apply_results") or []
                if isinstance(r, dict) and str(r.get("change_index", "")).isdigit()}
    for index, change in actionable:
        if index in outcomes:
            receipts[index] = outcomes[index]
        elif index in failures:
            receipts[index] = dict(_result(index, change, str(change.get("ad_id", "")), "failed"), error=failures[index])
        else:
            receipts.setdefault(index, _result(index, change, str(change.get("ad_id", "")), "not_sent"))
    return [receipts[index] for index in sorted(receipts)]


def _operation_errors(client, response) -> tuple[dict[int, str], list[str]]:
    mapped: dict[int, list[str]] = defaultdict(list)
    unmapped = []
    for error in _partial_errors(client, response):
        location = getattr(error, "location", None)
        index = next((int(getattr(e, "index", 0)) for e in getattr(location, "field_path_elements", []) or []
                      if getattr(e, "field_name", "") == "mutate_operations"), None)
        detail = str(getattr(error, "message", "Google Ads rejected the operation"))
        code = str(getattr(error, "error_code", "") or "").strip()
        detail += f" [code={code}]" if code else ""
        if index is None:
            unmapped.append(detail)
        else:
            mapped[index].append(detail)
    return {index: "; ".join(messages) for index, messages in mapped.items()}, unmapped


def _partial_errors(client, response) -> list:
    status = getattr(response, "partial_failure_error", None)
    if not status or not int(getattr(status, "code", 0) or 0):
        return []
    failure_type = type(client.get_type("GoogleAdsFailure"))
    return [error for detail in getattr(status, "details", []) for error in failure_type.deserialize(detail.value).errors]


def _error_text(exc: Exception) -> str:
    failure = getattr(exc, "failure", None)
    if failure is None:
        return str(exc)
    messages = []
    for error in failure.errors:
        detail = str(error.message)
        for label in ("error_code", "location"):
            value = str(getattr(error, label, "") or "").strip()
            detail += f" [{label.replace('error_', '')}={value}]" if value else ""
        messages.append(detail)
    request_id = str(getattr(exc, "request_id", "") or "").strip()
    return "; ".join(messages + ([f"request_id={request_id}"] if request_id else []))
