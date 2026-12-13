"""e2e-ads: Bob's end-to-end test plugin, against the made-up platform at the client setting api_base."""

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RECEIPT_KEYS = {"approved_hash", "applied", "applied_at", "applied_by", "apply_results"}


class SignInNeeded(Exception):
    pass


def plan_hash(plan: dict) -> str:
    """The approval hash Bob checks: the proposal's content without the receipts added after."""
    payload = {key: value for key, value in plan.items() if key not in RECEIPT_KEYS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def settings() -> dict:
    return json.loads(os.environ.get("BOB_SETTINGS") or "{}")


def call(method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
    url = settings()["api_base"].rstrip("/") + path
    headers = {"X-Partner-Key": os.environ.get("E2E_ADS_PARTNER_KEY", ""), "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SignInNeeded() from None
        raise SystemExit(f"the platform refused: {exc.code} {exc.read().decode()[:200]}") from None


def access_token() -> str:
    """This person's sign-in, traded for an access token."""
    path = os.environ.get("BOB_SIGN_IN_FILE")
    if not path:
        raise SignInNeeded()
    signed = json.loads(Path(path).read_text())
    body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": signed["refresh_token"],
                                   "client_id": signed["client_id"], "client_secret": signed["client_secret"]})
    request = urllib.request.Request(settings()["api_base"].rstrip("/") + "/token", data=body.encode(), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode())["access_token"]
    except urllib.error.HTTPError:
        raise SignInNeeded() from None


def report(args) -> None:
    account = os.environ["BOB_RESOURCE_ID"]
    days = call("GET", f"/accounts/{account}/report?" + urllib.parse.urlencode({"from": args.from_, "to": args.to}),
                token=access_token())["days"]
    lines = ["date,spend,clicks", *(f"{d['date']},{d['spend']},{d['clicks']}" for d in days)]
    data = Path(os.environ["BOB_DATA_DIR"])
    (data / f"report_{args.from_}_{args.to}.csv").write_text("\n".join(lines) + "\n")
    spend, clicks = sum(d["spend"] for d in days), sum(d["clicks"] for d in days)
    print(f"| date | spend | clicks |\n|---|---|---|")
    for d in days:
        print(f"| {d['date']} | {d['spend']} | {d['clicks']} |")
    print(f"\nTotal for {os.environ.get('BOB_RESOURCE_NAME')} ({account}), {args.from_}..{args.to}: "
          f"spend {spend}, clicks {clicks}")
    wiki = os.environ.get("BOB_WIKI_DIR")
    if wiki:
        page = Path(wiki) / "reports" / f"spend_{args.from_}_{args.to}.md"
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"# Spend {args.from_}..{args.to}\n\nSpend {spend}, clicks {clicks}.\n")


def summary(_args) -> None:
    """Works on the pulled files alone: no network, so it runs wherever Bob runs it."""
    spend = clicks = 0.0
    files = sorted(Path(os.environ["BOB_DATA_DIR"]).glob("report_*.csv"))
    for path in files:
        for line in path.read_text().splitlines()[1:]:
            _, day_spend, day_clicks = line.split(",")
            spend, clicks = spend + float(day_spend), clicks + float(day_clicks)
    print(f"{len(files)} reports: spend {spend:g}, clicks {clicks:g}")


def budget_propose(args) -> None:
    account, limit = os.environ["BOB_RESOURCE_ID"], settings().get("max_budget", 500)
    if args.budget > limit:
        raise SystemExit(f"{args.budget} is above this account's highest daily budget ({limit})")
    current = call("GET", f"/accounts/{account}", token=access_token())["budget"]
    plan = {"kind": "budget", "account": account, "changes": [{"account": account, "from": current, "to": args.budget}]}
    name = f"budget_{account}_{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.json"
    page = Path(os.environ["BOB_WIKI_DIR"]) / "proposals" / name
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(json.dumps(plan, indent=2) + "\n")
    print(f"Proposal: daily budget {current} -> {args.budget} for account {account}")
    print(f"approval_hash: {plan_hash(plan)}")


def budget_apply(_args) -> None:
    plan = json.loads(Path(os.environ["BOB_PROPOSAL_FILE"]).read_text())
    result = Path(os.environ["BOB_RESULT_DIR"]) / "result.json"
    receipts = []
    token = access_token()
    for change in plan["changes"]:
        receipts.append({"account": change["account"], "status": "pending"})
        result.write_text(json.dumps({"receipts": receipts, "complete": False}))
        sent = call("POST", f"/accounts/{change['account']}/budget", {"budget": change["to"]}, token=token)
        receipts[-1] = {"account": change["account"], "status": "applied", "platform_id": sent["change_id"]}
        result.write_text(json.dumps({"receipts": receipts, "complete": False}))
    result.write_text(json.dumps({"receipts": receipts, "complete": True,
                                  "summary": f"{len(receipts)} budget change(s) live"}))
    print(f"{len(receipts)} budget change(s) live")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="e2e-ads")
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("report")
    one.add_argument("--from", dest="from_", required=True, help="first day, YYYY-MM-DD")
    one.add_argument("--to", required=True, help="last day, YYYY-MM-DD")
    one.set_defaults(func=report)
    commands.add_parser("summary").set_defaults(func=summary)
    one = commands.add_parser("budget-propose")
    one.add_argument("--budget", type=float, required=True, help="the new daily budget")
    one.set_defaults(func=budget_propose)
    commands.add_parser("budget-apply").set_defaults(func=budget_apply)
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except SignInNeeded:
        print("BOB_ERROR_CODE=SIGN_IN_REQUIRED", file=sys.stderr)
        print("error: sign in to the e2e ad platform in Bob first", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
