#!/usr/bin/env python3
"""Bob's command line, as the `./bob` launcher runs it: Bob's own commands, and each plugin's commands through the
plugin in the chat that declares them (lib.bob.cli)."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lib.bob.cli import _COMMAND_MAP, build_parser, main  # noqa: E402
from lib.bob.support import _write_bob_launcher  # noqa: E402  (Dockerfile)

__all__ = ["main", "build_parser", "_write_bob_launcher"]

if __name__ == "__main__":
    raise SystemExit(main())
