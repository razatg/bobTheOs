"""(Meta Ads' copy of Bob's kernel/errors.py, unchanged: a plugin imports nothing of Bob's.)
Stable CLI error handling shared by Bob's command modules."""

from __future__ import annotations

import sys
from typing import NoReturn


class CommandError(SystemExit):
    """A command stopped with a message. On the command line it exits as before; a long-lived process
    such as Bob's tool server catches it and returns the message instead of shutting down."""

    def __init__(self, message: str, code: int = 1, error_code: str | None = None):
        super().__init__(code)
        self.message = message
        self.error_code = error_code


def die(message: str, code: int = 1, *, error_code: str | None = None) -> NoReturn:
    if error_code:
        print(f"BOB_ERROR_CODE={error_code}", file=sys.stderr)
    print(f"error: {message}", file=sys.stderr)
    raise CommandError(message, code, error_code)
