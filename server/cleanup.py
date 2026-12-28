"""Clear old data on Bob's server: from the Admin dashboard's STORAGE card, by hand, or from cron. Bob never runs
it on its own.

    python -m server.cleanup --days 30 --dry-run     what would go, deleting nothing
    python -m server.cleanup --days 30               delete it

What goes, when not written for --days:
- files plugin runs wrote in their data folders (kernel.runtime.data_log records them; files there from before
  Bob recorded them are recorded first, by their own last write); their record is kept, marked deleted, and a
  plugin that needs them again pulls them again;
- each run's own results folder (what mattered was saved to the wiki);
- the workspace of a conversation with no activity (the next message builds it again).

Never: the wiki, decisions, receipts, chat history, keys and sign-ins, plugins, a plugin's settings and logs
(dot-folders, logs/, .log and .jsonl), or a folder a run is working on right now.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from kernel.runtime import data_log

FOLDERS = ("run results", "chat workspaces")   # counted as folders, not files
STALE_RUN_HOURS = 12   # a run marker older than this was left by a crash, not a run still working


class Totals:
    def __init__(self):
        self.by = defaultdict(lambda: [0, 0])   # (client, what) -> [count, bytes]

    def add(self, client: str, what: str, files: int, size: int) -> None:
        self.by[(client, what)][0] += files
        self.by[(client, what)][1] += size

    def size(self) -> int:
        return sum(size for _, size in self.by.values())

    def lines(self, names: dict[str, str], verb: str) -> list[str]:
        if not self.by:
            return ["Nothing to clear."]
        return [f"{names.get(client, client or 'Bob')} · {what} · {_count(what, count)} · {size / 1e6:.1f} MB {verb}"
                for (client, what), (count, size) in sorted(self.by.items())]


def _count(what: str, count: int) -> str:
    unit = "folder" if what in FOLDERS else "file"
    return f"{count} {unit}{'s' if count != 1 else ''}"


def clear(db_path: str, state_root: Path, days: int, dry_run: bool) -> Totals:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    totals = Totals()
    with contextlib.closing(data_log.connect(db_path)) as db:
        busy = _busy(db)
        _adopt(db, state_root)
        _plugin_data(db, cutoff, busy, dry_run, totals)
        _results(state_root, cutoff, busy, dry_run, totals)
        _workspaces(db, state_root, cutoff, dry_run, totals)
        if not dry_run:
            db.commit()
    return totals


def _busy(db) -> set[str]:
    since = (datetime.now(timezone.utc) - timedelta(hours=STALE_RUN_HOURS)).isoformat(timespec="seconds")
    return {row["folder"] for row in db.execute("SELECT folder FROM data_runs WHERE started_at>?", (since,))}


def _adopt(db, state_root: Path) -> None:
    """Files in an account's data folder that no recorded run wrote (from before Bob recorded them): recorded
    now, by their own last write, so the same rule applies to them."""
    for resource in db.execute("SELECT id, client_instance_id, package_name FROM resources").fetchall():
        folder = state_root / "resources" / resource["client_instance_id"] / resource["id"] / "data"
        known = {row["path"] for row in db.execute("SELECT path FROM data_files WHERE folder=?", (str(folder),))}
        db.executemany(
            "INSERT OR IGNORE INTO data_files VALUES (?,?,?,?,'(before Bob recorded it)','',?,?,'kept',NULL)",
            [(str(folder), path, resource["client_instance_id"], resource["package_name"], size, _iso(mtime))
             for path, (size, mtime) in data_log.snapshot(folder).items() if path not in known])


def _plugin_data(db, cutoff: str, busy: set[str], dry_run: bool, totals: Totals) -> None:
    rows = db.execute("SELECT * FROM data_files WHERE status='kept' AND written_at<?", (cutoff,)).fetchall()
    for row in rows:
        if row["folder"] in busy:
            continue
        path = Path(row["folder"]) / row["path"]
        if not path.is_file() or path.is_symlink():
            _mark(db, row, dry_run)          # already gone: the record says so
            continue
        if _iso(path.stat().st_mtime) >= cutoff:
            continue                          # rewritten outside a recorded run since: not old after all
        size = path.stat().st_size
        if not dry_run:
            path.unlink()
        _mark(db, row, dry_run)
        totals.add(row["client_instance_id"], row["plugin"], 1, size)


def _mark(db, row, dry_run: bool) -> None:
    if not dry_run:
        db.execute("UPDATE data_files SET status='deleted', deleted_at=? WHERE folder=? AND path=?",
                   (_iso(), row["folder"], row["path"]))


def _results(state_root: Path, cutoff: str, busy: set[str], dry_run: bool, totals: Totals) -> None:
    """Each run's results folder: resources/<client>/<account>/results/<run>."""
    for run in sorted(state_root.glob("resources/*/*/results/*")):
        if not run.is_dir() or run.is_symlink() or str(run.parent.parent / "data") in busy:
            continue
        if _iso(_newest(run)) < cutoff:
            size = _size(run)
            if not dry_run:
                shutil.rmtree(run, ignore_errors=True)
            totals.add(run.parent.parent.parent.name, "run results", 1, size)


def _workspaces(db, state_root: Path, cutoff: str, dry_run: bool, totals: Totals) -> None:
    """The workspace of each conversation with no activity since the cutoff and no job going."""
    rows = db.execute("SELECT c.client_instance_id, c.workspace_id FROM conversations c WHERE c.last_activity_at<? AND "
                      "NOT EXISTS (SELECT 1 FROM jobs j WHERE j.conversation_id=c.id AND j.status IN "
                      "('queued','running'))", (cutoff,)).fetchall()
    for row in rows:
        folder = state_root / "runtime" / "conversations" / row["workspace_id"]
        if folder.is_dir() and not folder.is_symlink():
            size = _size(folder)
            if not dry_run:
                shutil.rmtree(folder, ignore_errors=True)
            totals.add(row["client_instance_id"], "chat workspaces", 1, size)


def _newest(folder: Path) -> float:
    return max([folder.stat().st_mtime, *(p.stat().st_mtime for p in folder.rglob("*") if not p.is_symlink())])


def _size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file() and not p.is_symlink())


def _iso(timestamp: float | None = None) -> str:
    moment = datetime.fromtimestamp(timestamp, timezone.utc) if timestamp else datetime.now(timezone.utc)
    return moment.isoformat(timespec="seconds")


def _client_names(db_path: str) -> dict[str, str]:
    with contextlib.closing(data_log.connect(db_path)) as db:
        return {row["id"]: row["display_name"] for row in db.execute("SELECT id, display_name FROM client_instances")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m server.cleanup", description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, required=True, help="clear what was not written for this many days")
    parser.add_argument("--dry-run", action="store_true", help="list what would go; delete nothing")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be 1 or more")
    db_path, state_root = os.environ.get("BOB_METADATA_DB", ""), os.environ.get("BOB_STATE_ROOT", "")
    if not db_path or not state_root:
        parser.error("run it where Bob runs: BOB_METADATA_DB and BOB_STATE_ROOT must be set")
    totals = clear(db_path, Path(state_root), args.days, args.dry_run)
    print("\n".join(totals.lines(_client_names(db_path), "would be deleted" if args.dry_run else "deleted")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
