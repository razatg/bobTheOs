"""Bob's own command helpers (self-improvement signals, dates, snapshots): what `./bob`'s own commands share.
Moved unchanged from lib/bob/platform/core.py, which held them with Google Ads' helpers before Google Ads became a
plugin that carries its own (packages/google_ads/tools/platform)."""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.metadata as importlib_metadata
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from kernel.dates import normalize_period_name, resolve_period_dates, today
from kernel.errors import die

ROOT = Path(__file__).resolve().parents[2]
STATE_ROOT = Path(os.getenv("BOB_STATE_ROOT", str(ROOT))).expanduser().resolve()
SIGNAL_LOG_PATH = STATE_ROOT / "logs" / "session-signals.jsonl"
SELF_IMPROVE_DIR = STATE_ROOT / "wiki" / "_self-improve"
SNAPSHOT_DEFAULT_DIR = ROOT / ".local" / "vm-snapshot"
VENV_DIR = ROOT / ".venv"
UV_RUNTIME_DIR = ROOT / "runtime" / "uv"
UV_BINARY = UV_RUNTIME_DIR / ("uv.exe" if os.name == "nt" else "uv")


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


def _uv_executable() -> str | None:
    """Return uv from PATH or Bob's private runtime location."""
    found = shutil.which("uv")
    if found:
        return found
    if UV_BINARY.exists() and os.access(UV_BINARY, os.X_OK):
        return str(UV_BINARY)
    return None


def _uv_sync_command(extra: str | None = None) -> list[str]:
    uv = _uv_executable()
    if not uv:
        die(
            "Bob needs its local runtime manager (uv), but it is not available. "
            "Run ./bob again with network access enabled so Bob can install it."
        )
    command = [uv, "sync", "--project", str(ROOT), "--python", "3.12"]
    if extra:
        command.extend(["--extra", extra])
    return command




def _write_bob_launcher() -> None:
    launcher = ROOT / "bob"
    launcher.write_text(
        "#!/bin/bash\n"
        "# bob - launcher backed by uv-managed, self-healing Python dependencies.\n"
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
        'UV_DIR="$DIR/runtime/uv"\n'
        'UV_BIN="$UV_DIR/uv"\n'
        "\n"
        'if command -v uv >/dev/null 2>&1; then\n'
        '    UV_BIN="$(command -v uv)"\n'
        'elif [ ! -x "$UV_BIN" ]; then\n'
        '    if ! command -v curl >/dev/null 2>&1; then\n'
        '        echo "Bob needs uv to manage its local runtime, and curl to install uv automatically." >&2\n'
        '        exit 1\n'
        '    fi\n'
        '    mkdir -p "$UV_DIR"\n'
        '    UV_INSTALLER="$(mktemp "${TMPDIR:-/tmp}/bob-uv.XXXXXX.sh")"\n'
        '    trap "rm -f \\\"$UV_INSTALLER\\\"" EXIT\n'
        '    echo "Bob is installing its local runtime manager..."\n'
        '    if ! curl --fail --location --silent --show-error https://astral.sh/uv/install.sh --output "$UV_INSTALLER"; then\n'
        '        echo "Bob could not download its runtime manager. Check network access and try again." >&2\n'
        '        exit 1\n'
        '    fi\n'
        '    UV_INSTALL_DIR="$UV_DIR" UV_NO_MODIFY_PATH=1 sh "$UV_INSTALLER" >/dev/null\n'
        'fi\n'
        '\n'
        'if [ ! -x "$UV_BIN" ] && ! command -v uv >/dev/null 2>&1; then\n'
        '    echo "Bob could not find a usable uv runtime manager." >&2\n'
        '    exit 1\n'
        'fi\n'
        'if [ ! -x "$UV_BIN" ]; then UV_BIN="$(command -v uv)"; fi\n'
        '# Inside the brain\'s sandbox the home folder is read-only, and uv stops if it cannot write its cache.\n'
        'if [ -z "${UV_CACHE_DIR:-}" ]; then\n'
        '    UV_HOME_CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/uv"\n'
        '    if ! { mkdir -p "$UV_HOME_CACHE" && [ -w "$UV_HOME_CACHE" ]; } 2>/dev/null; then\n'
        '        export UV_CACHE_DIR="${TMPDIR:-/tmp}/bob-uv-cache"\n'
        '    fi\n'
        'fi\n'
        'exec "$UV_BIN" run --project "$DIR" --python 3.12 python "$DIR/lib/datapull.py" "$@"\n'
    )
    launcher.chmod(0o755)




def _capability_installed(capability: str) -> bool:
    """True when every package of this optional extra in pyproject.toml is already installed."""
    import tomllib
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    for requirement in extras[capability]:
        name = re.split(r"[\s<>=!~;\[]", requirement, maxsplit=1)[0]
        try:
            importlib_metadata.version(name)
        except importlib_metadata.PackageNotFoundError:
            return False
    return True


def _install_capability(capability: str) -> None:
    """Install an optional capability into Bob's uv-managed environment, if it is missing.
    The hosted image ships every extra and is read-only to the brains, so there this does nothing.
    `--inexact` adds the extra without removing another one already installed."""
    if _capability_installed(capability):
        return
    print(f"  Adding Bob's {capability} tools...")
    subprocess.check_call([*_uv_sync_command(extra=capability), "--inexact"], cwd=ROOT)
