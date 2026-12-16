"""What a run saved, in words: which command made each table, its rows and its columns.

A plugin saves a table and says little about it, and an agent that guesses the columns adds up the wrong one.
Bob says it for every plugin, from what it knows (the plugin, resource and command) and from the file itself.
What the data means (units, gaps) is the plugin's to print (contract, section 3).
"""

from __future__ import annotations

import csv
import shlex
from collections.abc import Iterable
from pathlib import Path

MOST_TABLES = 12
MOST_COLUMNS = 80
LONGEST_OPTION = 80
COUNT_ROWS_UP_TO = 100 * 1024 ** 2     # bytes; a bigger file is described without its row count


def describe(paths: Iterable[Path], plugin: str, resource: str, words: list[str]) -> str:
    """One line per CSV among `paths`, under the command that saved them; empty when it saved none."""
    tables = sorted(path for path in paths if path.suffix.lower() == ".csv")
    lines = [line for line in map(_line, tables[:MOST_TABLES]) if line]
    if not lines:
        return ""
    command = shlex.join(word if len(word) <= LONGEST_OPTION else word[:LONGEST_OPTION] + "…" for word in words)
    if len(tables) > MOST_TABLES:
        lines.append(f"- and {len(tables) - MOST_TABLES} more in the same folders")
    return f"Tables saved by {plugin}{f' for {resource}' if resource else ''}, command `{command}`:\n" + "\n".join(lines)


def _line(path: Path) -> str:
    try:
        with path.open(newline="", encoding="utf-8-sig", errors="replace") as handle:
            reader = csv.reader(handle)
            columns = next(reader, [])
            rows = sum(1 for row in reader if row) if path.stat().st_size <= COUNT_ROWS_UP_TO else None
    except (OSError, csv.Error):
        return ""
    if not columns:
        return f"- {path}: empty"
    more = f", and {len(columns) - MOST_COLUMNS} more" if len(columns) > MOST_COLUMNS else ""
    count = "a large file" if rows is None else f"{rows:,} row{'' if rows == 1 else 's'}"
    return f"- {path}: {count}. Columns, in order: {', '.join(columns[:MOST_COLUMNS])}{more}"
