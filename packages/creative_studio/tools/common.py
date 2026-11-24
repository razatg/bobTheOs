"""What every Creative Studio command shares: where its runs live, the files it was given, its key, and
the result it leaves for Bob's memory.

Bob's `./bob run` gives a command (kernel contract, see Bob's `kernel/runtime/handover.py`):
  BOB_DATA_DIR    this client's Creative Studio folder; runs are kept under runs/<run id>/
  BOB_INPUT_DIR   read-only copies of the files named on the command line
  BOB_SECRETS_FILE  {"api_key": ...} set by the Admin for this client
  BOB_RESULT_DIR  where result.json (and the files it lists) tell Bob what to save to the wiki
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

RUN_ID = re.compile(r"[A-Za-z0-9_-]{6,64}")
PAGE_FOLDERS = ("outputs", "references", "details")


def die(message: str) -> NoReturn:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(2)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        die(f"could not read {label}: {path.name}: {exc}")
    if not isinstance(value, dict):
        die(f"{label} must contain a JSON object: {path.name}")
    return value


def data_dir() -> Path:
    return Path(os.environ.get("BOB_DATA_DIR") or ".").resolve()


def run_root(run_id: str) -> Path:
    if not RUN_ID.fullmatch(run_id):
        die("run ID must contain only letters, numbers, underscores, or hyphens")
    return data_dir() / "runs" / run_id


def input_file(value: str, label: str) -> Path:
    """A file this command was given (copied in by Bob) or one of its own run files."""
    path = Path(str(value)).expanduser().resolve()
    roots = [Path(os.environ[key]).resolve() for key in ("BOB_INPUT_DIR",) if os.environ.get(key)] + [data_dir()]
    if not any(path == root or root in path.parents for root in roots):
        die(f"{label} must be a file given to this command")
    if not path.is_file() or path.is_symlink():
        die(f"{label} not found: {path.name}")
    return path


def provider_key() -> str:
    secrets = os.environ.get("BOB_SECRETS_FILE", "")
    try:
        key = str(json.loads(Path(secrets).read_text()).get("api_key", "")).strip() if secrets else ""
    except (OSError, ValueError):
        key = ""
    if not key:
        die("creative generation is not connected for this client; ask the Admin to add the Gemini API key")
    return key


def leave_result(run_dir: Path, title: str, key: str, *, editable: bool = False) -> None:
    """Hand the run's page and files to Bob, who saves them to the wiki with where they came from."""
    out = os.environ.get("BOB_RESULT_DIR", "")
    if not out:
        return
    result = Path(out)
    files = []
    for name in (*PAGE_FOLDERS, "creative.json"):
        source = run_dir / name
        if source.is_dir():
            shutil.copytree(source, result / name, dirs_exist_ok=True)
            files += [str(path.relative_to(result)) for path in sorted((result / name).rglob("*")) if path.is_file()]
        elif source.is_file():
            shutil.copyfile(source, result / name)
            files.append(name)
    shutil.copyfile(run_dir / "index.md", result / "page.md")
    (result / "result.json").write_text(json.dumps({
        "kind": "creative", "title": title, "key": key, "body_file": "page.md", "files": files, "editable": editable,
    }, indent=2))
