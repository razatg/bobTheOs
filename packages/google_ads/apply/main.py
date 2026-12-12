"""`python -m apply <kind>`: make one approved Google Ads proposal live, inside Bob's plugin sandbox.

Bob's kernel (kernel.runtime.make_live) has already checked the approval and the user's permission. This
reads what it hands over: the proposal (BOB_PROPOSAL_FILE, with copies of the files it lists), the user's own
Google sign-in (BOB_SIGN_IN_FILE), the account (BOB_RESOURCE_ID), its settings with the client's manager account
(BOB_SETTINGS) and its goals (BOB_GOALS).
It reports every change's receipt in result.json before and after sending (BOB_RESULT_DIR), and never
writes Bob's state.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

SIGN_IN_FIELDS = ("developer_token", "client_id", "client_secret", "refresh_token")


class ApplyError(Exception):
    """The proposal cannot be applied; nothing was sent."""


class Report:
    """result.json for Bob's kernel: written before anything is sent, and after each change."""

    def __init__(self, path: Path | None):
        self.path = path

    def write(self, receipts: list[dict], complete: bool = False, summary: str = "") -> None:
        if not self.path:
            return
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps({"receipts": receipts, "complete": complete, "summary": summary},
                                   indent=2, default=str))
        os.replace(temp, self.path)


def google_client(sign_in_file: str, manager_account: str = ""):
    """The Google Ads API client for the user's own sign-in, through the client's manager account (MCC) if any."""
    from google.ads.googleads.client import GoogleAdsClient  # type: ignore

    if not sign_in_file:
        raise ApplyError("Google Ads is not connected for this user: connect Google Ads in Bob first")
    values = json.loads(Path(sign_in_file).read_text())
    config = {key: str(values[key]) for key in SIGN_IN_FIELDS if values.get(key)}
    mcc = "".join(ch for ch in manager_account if ch.isdigit())
    if mcc:
        config["login_customer_id"] = mcc
    return GoogleAdsClient.load_from_dict({**config, "use_proto_plus": True})


def account_profile(env: Mapping[str, str]) -> dict:
    """The account's settings and goals, under the names the checks read."""
    account = env.get("BOB_RESOURCE_ID", "").replace("-", "")
    if not account.isdigit():
        raise ApplyError("no Google Ads account was handed to this run")
    settings = json.loads(env.get("BOB_SETTINGS") or "{}")
    return dict(settings, goals=json.loads(env.get("BOB_GOALS") or "{}"), google_ads_customer_id=account)


def _kinds() -> dict[str, Callable]:
    from . import bid_budget, creative_copy, static_variants
    return {"bid-budget": bid_budget.apply, "creative-copy": creative_copy.apply,
            "static-variants": static_variants.apply}


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None, client=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="python -m apply")
    parser.add_argument("kind", choices=sorted(_kinds()))
    kind = parser.parse_args(argv).kind
    result_dir = env.get("BOB_RESULT_DIR", "")
    report = Report(Path(result_dir) / "result.json" if result_dir else None)
    try:
        plan = json.loads(Path(env["BOB_PROPOSAL_FILE"]).read_text())
        profile = account_profile(env)
        if str(plan.get("customer_id", "")).replace("-", "") != profile["google_ads_customer_id"]:
            raise ApplyError("the proposal belongs to a different Google Ads account")
        client = client or google_client(env.get("BOB_SIGN_IN_FILE", ""), str(profile.get("mcc_id") or ""))
        receipts, complete, summary = _kinds()[kind](client, plan, profile, report)
    except (ApplyError, KeyError, ValueError) as exc:
        print(f"nothing was sent: {exc}", file=sys.stderr)
        return 2
    report.write(receipts, complete, summary)
    print(summary)
    return 0 if complete else 2


def plan_file(plan: dict, written: str) -> Path:
    """The read-only copy of a file the proposal lists, by the path written in it."""
    copy = (plan.get("files") or {}).get(str(written))
    if not copy:
        raise ApplyError(f"the proposal does not list {written}")
    return Path(copy)


def done(receipts: list[dict], key: str) -> set:
    """Keys of changes an earlier attempt already made live."""
    return {str(item.get(key)) for item in receipts if item.get("status") in {"ok", "replaced", "paused"}}


def summary_table(receipts: list[dict], columns: tuple[str, ...]) -> str:
    """A Markdown table of receipts, for Bob to show the user."""
    head = "| " + " | ".join((*columns, "status", "detail")) + " |"
    rows = [head, "|" + "---|" * (len(columns) + 2)]
    for item in receipts:
        cells = [str(item.get(column, "")) for column in columns]
        detail = str(item.get("error") or "").replace("|", "/").replace("\n", " ")
        rows.append("| " + " | ".join((*cells, str(item.get("status", "")), detail)) + " |")
    live = sum(item.get("status") in {"ok", "replaced", "paused"} for item in receipts)
    return "\n".join([f"{live} of {len(receipts)} changes live.", "", *rows])
