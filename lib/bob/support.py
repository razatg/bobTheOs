"""Bob's own command helpers (self-improvement signals, dates, snapshots): what `./bob`'s own commands share.
Google Ads, once in Bob, is a plugin in its own repository and carries its own helpers."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

from kernel.dates import normalize_period_name, resolve_period_dates, today  # noqa: F401  (others import today and die from here)
from kernel.errors import die  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
STATE_ROOT = Path(os.getenv("BOB_STATE_ROOT", str(ROOT))).expanduser().resolve()
SIGNAL_LOG_PATH = STATE_ROOT / "logs" / "session-signals.jsonl"
SELF_IMPROVE_DIR = STATE_ROOT / "wiki" / "_self-improve"
SNAPSHOT_DEFAULT_DIR = ROOT / ".local" / "vm-snapshot"
VENV_DIR = ROOT / ".venv"


def chat_resource_folder() -> str:
    """The wiki folder of the resource this chat's commands are for, if there is one clear one (signals note it)."""
    try:
        from kernel.memory.commands import conversation_resource
        return conversation_resource()["folder"]
    except Exception:
        return ""


def cmd_resolve_dates(args: argparse.Namespace) -> None:
    """Print concrete date ranges for a named period so the agent can construct fetch commands."""
    import calendar as _cal
    period = args.period.strip()
    if normalize_period_name(period) == "partial_wow":
        n = args.n if args.n else 3
        period = f"partial_wow_{n}"

    windows = resolve_period_dates(period)
    labels = ["current", "baseline", "prior-2"]
    day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    print(f"\nPeriod: {args.period}" + (f"  (first {args.n} days of week vs prior week)" if "partial_wow" in period else ""))
    print(f"  {'':12}  {'from':12}  {'to':12}  label")
    print(f"  {'':12}  {'────────────':12}  {'────────────':12}  ─────────────────────")
    for i, (start, end) in enumerate(windows):
        label = labels[i] if i < len(labels) else f"window-{i}"
        iso_w = start.isocalendar()
        week_label = f"W{iso_w.week} ({day_names[start.weekday()]} {start.day} {_cal.month_abbr[start.month]}–{day_names[end.weekday()]} {end.day} {_cal.month_abbr[end.month]})"
        print(f"  {label:<12}  {str(start):12}  {str(end):12}  {week_label}")
    print()


def log_signal(
    event_type: str,
    note: str,
    account: str = "",
    user_text: str = "",
    intent: str = "",
    artifact: str = "",
    severity: str = "",
    source: str = "",
) -> dict:
    """Append one self-improvement signal to logs/session-signals.jsonl.

    Records only friction moments (a stumble, retry, correction, failsafe) — never
    the full conversation. Agent-agnostic: any agent (Claude, Gemini, Codex) captures
    signal by calling `./bob log-signal` or `./bob session-debrief`, so this depends on
    no runtime internals. `source` records how the signal was captured — "cli"
    (self-instrumented), "inline" (a mid-session log-signal), or "debrief" (a batched
    session-debrief at a success beat) — so a self-improve pass can see which path fired.
    Absent optional fields are omitted (not null), matching log_pull style.
    """
    SIGNAL_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
        "event_type": event_type,
        "note": note,
    }
    if user_text:
        entry["user_text"] = user_text[:280]
    if intent:
        entry["intent"] = intent
    if artifact:
        entry["artifact"] = artifact
    if severity:
        entry["severity"] = severity
    if source:
        entry["source"] = source
    if account:
        entry["account"] = account
    agent = os.getenv("BOB_AGENT", "")
    if agent:
        entry["agent"] = agent
    with SIGNAL_LOG_PATH.open("a") as f:
        json.dump(entry, f)
        f.write("\n")
    return entry


def _read_signal_log() -> list[dict]:
    """Read logs/session-signals.jsonl into a list of dicts, tolerant of bad lines."""
    if not SIGNAL_LOG_PATH.exists():
        return []
    out = []
    for line in SIGNAL_LOG_PATH.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# The `./bob` launcher and Bob's uv-managed environment (the image writes the launcher: Dockerfile).

def _venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python3"








def _write_bob_launcher() -> None:
    launcher = ROOT / "bob"
    launcher.write_text(
        "#!/bin/bash\n"
        "# bob - runs Bob's commands with the Python Bob was installed with.\n"
        "set -e\n"
        "\n"
        'SOURCE="${BASH_SOURCE[0]}"\n'
        'while [ -h "$SOURCE" ]; do\n'
        '    SOURCE_DIR="$(cd "$(dirname "$SOURCE")" && pwd)"\n'
        '    SOURCE_TARGET="$(readlink "$SOURCE")"\n'
        '    if [[ "$SOURCE_TARGET" = /* ]]; then SOURCE="$SOURCE_TARGET"; else SOURCE="$SOURCE_DIR/$SOURCE_TARGET"; fi\n'
        'done\n'
        'DIR="$(cd "$(dirname "$SOURCE")" && pwd)"\n'
        "\n"
        '# What was installed, as it is: in a chat there is no internet, and nothing may be downloaded.\n'
        'if [ -x "$DIR/.venv/bin/python" ]; then\n'
        '    exec "$DIR/.venv/bin/python" "$DIR/lib/datapull.py" "$@"\n'
        'fi\n'
        'echo "Bob is not installed here: run uv sync in $DIR first." >&2\n'
        'exit 1\n'
    )
    launcher.chmod(0o755)






