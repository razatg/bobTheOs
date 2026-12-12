#!/usr/bin/env python3
"""One-time move of Google Ads history into each account's own data folder.

Google Ads used to keep every account's pulls in folders shared by all clients:
    <state>/garf/outputs/raw/<query>/<customer id>_*      raw pulls
    <state>/data/processed/<customer id>/                 processed tables
    <state>/logs[/clients/<client>]/pull-log.jsonl        which pulls ran
It now runs as a plugin and keeps them in the data folder Bob gives each account (resource):
    <state>/resources/<client>/<resource id>/data/        the same layout inside

    python scripts/move_google_ads_history.py --state /data --db /data/bob.db           # list what would move
    python scripts/move_google_ads_history.py --state /data --db /data/bob.db --apply   # copy it

It copies, never deletes: the shared folders stay as they were until someone removes them. Files already in an
account's folder are left alone, so running it again is safe.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Account:
    client: str
    resource: str
    customer_id: str
    name: str
    files: list[tuple[Path, Path]] = field(default_factory=list)   # (shared file, its place in the account)
    pulls: list[dict] = field(default_factory=list)                 # pull-log entries for this account


def accounts(db: Path, state: Path) -> list[Account]:
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
        rows = connection.execute("SELECT client_instance_id, id, external_id, name FROM resources "
                                  "WHERE package_name = 'google-ads' ORDER BY client_instance_id, name").fetchall()
    return [Account(client, resource, "".join(ch for ch in str(external or "") if ch.isdigit()), name)
            for client, resource, external, name in rows]


def plan(account: Account, state: Path) -> Account:
    data = state / "resources" / account.client / account.resource / "data"
    if not account.customer_id:
        return account
    raw = state / "garf" / "outputs" / "raw"
    for query in sorted(raw.iterdir()) if raw.is_dir() else []:
        for path in sorted(query.glob(f"{account.customer_id}_*")):
            account.files.append((path, data / "garf" / "outputs" / "raw" / query.name / path.name))
    processed = state / "data" / "processed" / account.customer_id
    for path in sorted(processed.rglob("*")) if processed.is_dir() else []:
        if path.is_file() and not path.is_symlink():
            account.files.append((path, data / "data" / "processed" / account.customer_id / path.relative_to(processed)))
    account.files = [(source, target) for source, target in account.files if not target.exists()]
    for log in (state / "logs" / "clients" / account.client / "pull-log.jsonl", state / "logs" / "pull-log.jsonl"):
        for line in log.read_text().splitlines() if log.is_file() else []:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if str(entry.get("account", "")).replace("-", "") == account.customer_id:
                output = str(entry.get("output_file") or "")
                if output.startswith(str(state)):
                    entry["output_file"] = str(data) + output[len(str(state)):]
                account.pulls.append(entry)
    return account


def apply(account: Account, state: Path) -> None:
    data = state / "resources" / account.client / account.resource / "data"
    for source, target in account.files:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    log = data / "logs" / "pull-log.jsonl"
    if account.pulls and not log.exists():
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("".join(json.dumps(entry) + "\n" for entry in account.pulls))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--state", required=True, type=Path, help="Bob's state root (BOB_STATE_ROOT on the server)")
    parser.add_argument("--db", required=True, type=Path, help="Bob's metadata database (BOB_METADATA_DB)")
    parser.add_argument("--apply", action="store_true", help="copy; without it, only list what would move")
    args = parser.parse_args()
    state = args.state.resolve()
    found = [plan(account, state) for account in accounts(args.db, state)]
    if not found:
        print("No Google Ads accounts in this Bob.")
        return 0
    for account in found:
        size = sum(source.stat().st_size for source, _ in account.files)
        print(f"{account.client} / {account.name} ({account.customer_id or 'no customer id'}): "
              f"{len(account.files)} files, {size / 1e6:.1f} MB, {len(account.pulls)} pull-log entries"
              f" -> resources/{account.client}/{account.resource}/data/")
        if args.apply:
            apply(account, state)
    print("copied" if args.apply else "nothing copied: run again with --apply to copy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
