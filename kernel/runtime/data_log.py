"""Bob's record of the files plugin runs write in their data folders, so old data can be cleared later
(server.cleanup) without any plugin keeping track of it.

Every run (kernel.runtime.run.run_command) is watched: the files in its data folder before and after, and each
one that is new or changed is recorded in Bob's database (`data_files`), with the run, command and plugin that
wrote it. Settings and logs are never recorded, so never cleared: anything in a dot-folder (`.bob/`) or a `logs/`
folder, and `.log` and `.jsonl` files. While a run works on a folder it is listed in `data_runs`, and the
cleanup leaves that folder alone.
"""

from __future__ import annotations

import contextlib
import sqlite3
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS data_files (
  folder TEXT NOT NULL, path TEXT NOT NULL, client_instance_id TEXT NOT NULL DEFAULT '', plugin TEXT NOT NULL,
  command TEXT NOT NULL, run TEXT NOT NULL, bytes INTEGER NOT NULL, written_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'kept', deleted_at TEXT, PRIMARY KEY (folder, path)
);
CREATE INDEX IF NOT EXISTS idx_data_files_age ON data_files(status, written_at);
CREATE TABLE IF NOT EXISTS data_runs (id TEXT PRIMARY KEY, folder TEXT NOT NULL, started_at TEXT NOT NULL);
"""
LOG_SUFFIXES = {".log", ".jsonl"}


def never_cleared(relative: Path) -> bool:
    """Settings and logs: kept for as long as the plugin is used."""
    return any(part.startswith(".") or part == "logs" for part in relative.parts[:-1]) \
        or relative.name.startswith(".") or relative.suffix in LOG_SUFFIXES


def snapshot(folder: Path) -> dict[str, tuple[int, float]]:
    """Each file that may be cleared: its path in the folder, size and last write."""
    found: dict[str, tuple[int, float]] = {}
    if not folder.is_dir():
        return found
    for path in folder.rglob("*"):
        relative = path.relative_to(folder)
        if path.is_file() and not path.is_symlink() and not never_cleared(relative):
            stat = path.stat()
            found[relative.as_posix()] = (stat.st_size, stat.st_mtime)
    return found


def connect(db_path: str) -> sqlite3.Connection:
    db = sqlite3.connect(db_path, timeout=20)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


@contextlib.contextmanager
def watching(folder: Path, plugin: str, command: str, run: str, db_path: str, client: str = "") -> Iterator[list[str]]:
    """Around one run: record what it wrote in `folder`, and list it (filled in when the run ends). Without Bob's
    database (a plugin's own check) it is only listed."""
    before, wrote = snapshot(folder), []
    if not db_path:
        yield wrote
        wrote += _written(folder, before)
        return
    marker = uuid.uuid4().hex
    with contextlib.closing(connect(db_path)) as db, db:
        db.execute("INSERT INTO data_runs VALUES (?,?,?)", (marker, str(folder), _iso()))
    try:
        yield wrote
    finally:
        written = _written(folder, before)
        wrote += written
        _record(folder, written, plugin, command, run, db_path, client, marker)


def _written(folder: Path, before: dict) -> dict[str, tuple[int, float]]:
    return {path: seen for path, seen in snapshot(folder).items() if before.get(path) != seen}


def _record(folder: Path, written: dict, plugin: str, command: str, run: str, db_path: str, client: str,
            marker: str) -> None:
    with contextlib.closing(connect(db_path)) as db, db:
        db.executemany(
            "INSERT INTO data_files VALUES (?,?,?,?,?,?,?,?, 'kept', NULL) ON CONFLICT(folder, path) DO UPDATE SET "
            "client_instance_id=excluded.client_instance_id, plugin=excluded.plugin, command=excluded.command, "
            "run=excluded.run, bytes=excluded.bytes, written_at=excluded.written_at, status='kept', deleted_at=NULL",
            [(str(folder), path, client, plugin, command, run, size, _iso(mtime)) for path, (size, mtime) in written.items()])
        db.execute("DELETE FROM data_runs WHERE id=?", (marker,))


def _iso(timestamp: float | None = None) -> str:
    moment = datetime.fromtimestamp(timestamp, timezone.utc) if timestamp else datetime.now(timezone.utc)
    return moment.isoformat(timespec="seconds")
