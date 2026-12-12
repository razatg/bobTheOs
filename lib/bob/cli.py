"""Stable Bob command-line parser and dispatcher."""

from __future__ import annotations

import argparse
import os
import sys

from lib.bob.self_improve import *
from lib.bob.snapshot import *
from lib.bob.support import chat_resource_folder, cmd_resolve_dates, log_signal


def build_parser() -> argparse.ArgumentParser:
    """Bob's own commands. A plugin's commands are not here: `./bob <command>` runs the plugin in this chat that
    declares it (kernel.runtime.cli.run_declared)."""
    parser = argparse.ArgumentParser(prog="bob-data", description="Bob's commands")
    sub = parser.add_subparsers(dest="command", required=True)
    from kernel.memory.commands import register_commands as register_memory
    register_memory(sub)
    from kernel.runtime.cli import register_commands as register_package_run
    register_package_run(sub)


    sig_parser = sub.add_parser("log-signal", help="record a self-improvement signal (a friction moment) — agent-agnostic")
    sig_parser.add_argument("--type", required=True, help="event type: failsafe|tool_error|retry|user_correction|plan_rejection|redundant_fetch|friction (free-form allowed)")
    sig_parser.add_argument("--note", required=True, help="one-line description of the stumble")
    sig_parser.add_argument("--user-text", dest="user_text", default="", help="the triggering user input (truncated to 280)")
    sig_parser.add_argument("--intent", default="", help="intent/route involved, e.g. compare-weeks")
    sig_parser.add_argument("--artifact", default="", help="best guess at the responsible file/rule")
    sig_parser.add_argument("--severity", default="", help="blocked|wrong|friction|cosmetic — feeds ranking")
    sig_parser.add_argument("--account", default="", help="override active account (defaults to active profile)")
    sig_parser.set_defaults(func=log_signal_cmd)

    sd_parser = sub.add_parser("session-debrief", help="record a batch of friction signals captured at a session success beat (consent-based)")
    sd_parser.add_argument("--signals", required=True, help="JSON array of signal objects; each needs event_type + note, plus optional user_text/intent/artifact/severity")
    sd_parser.add_argument("--account", default="", help="override active account (defaults to active profile)")
    sd_parser.set_defaults(func=session_debrief)

    si_parser = sub.add_parser("self-improve", help="summarise logged signals + point to files for a self-improvement pass")
    si_parser.set_defaults(func=self_improve)


    rd_parser = sub.add_parser("resolve-dates", help="resolve a period expression to concrete date ranges")
    rd_parser.add_argument(
        "--period", required=True,
        help="ISO date (YYYY-MM-DD) or period name: yesterday, yesterday-vs-sdlw, last-week, last-complete-week, wow, mom, mtd, 3week-rolling, bid-budget-weeks, partial-wow",
    )
    rd_parser.add_argument(
        "--n", type=int, default=3,
        help="number of days for partial-wow (default: 3)",
    )
    rd_parser.set_defaults(func=cmd_resolve_dates)


    snapshot_parser = sub.add_parser("snapshot-pull", help="pull a safe VM data snapshot for local inspection")
    snapshot_parser.add_argument("--ssh-host", help="SSH target, e.g. user@vm-host")
    snapshot_parser.add_argument("--gcloud-instance", help="Google Compute Engine instance, e.g. bob-frm-mktg")
    snapshot_parser.add_argument("--gcloud-zone", help="Google Cloud zone, e.g. us-central1-b")
    snapshot_parser.add_argument("--gcloud-project", help="Google Cloud project ID")
    snapshot_parser.add_argument("--remote-dir", default="", help="remote Bob repository directory")
    snapshot_parser.add_argument("--local-dir", default="", help="local snapshot directory")
    snapshot_parser.set_defaults(func=snapshot_pull)

    return parser


_COMMAND_MAP = """Bob — Performance Marketing Analyst CLI

SETUP
  resources                     Show each plugin's resources in this chat; the default one is marked
  <command> --resource NAME     Run any command for another resource in this chat (its name or own id)

PLUGINS
  <command>                     A command a plugin in this chat declares (e.g. compare-weeks): runs that plugin
  run <plugin> <command>        The same, naming the plugin (--list to see every plugin's commands)

MEMORY
  brief                         The plugin's situation brief with goals, account rules and prior decisions
  search                        Search account knowledge and decision history
  skills search                 Find a situational recipe
  decision                      Record, recall, link or review a decision
  ledger                        What was found, proposed, approved, applied and reviewed

UTILITIES
  resolve-dates                 Resolve a period name to concrete date ranges
  log-signal                    Record a self-improvement signal (a friction moment)
  session-debrief               Record a batch of friction signals at a session success beat
  self-improve                  Summarise signals for a self-improvement pass
  snapshot-pull                 Pull a safe VM data snapshot for local inspection (on demand)

For any subcommand: ./bob <name> --help
"""


def _auto_log_cli_failure(command: str, argv: list[str], detail: str) -> None:
    """Self-instrumentation: record a tool_error signal when a CLI command fails.

    Agent-agnostic — fires regardless of who invoked ./bob, with no agent cooperation,
    so the hard signals land even when an agent stays quiet. Best-effort: signal logging
    must never mask or replace the original error. Skips the self-improvement commands
    themselves to avoid noise/recursion.
    """
    if command in ("log-signal", "session-debrief", "self-improve"):
        return
    try:
        account = chat_resource_folder()
        log_signal(
            event_type="tool_error",
            note=f"bob {' '.join(argv)} failed: {detail}"[:280],
            account=account,
            intent=command,
            severity="friction",
            source="cli",
        )
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help"):
        sys.stdout.write(_COMMAND_MAP)
        return 0
    parser = build_parser()
    if argv[0] not in _commands(parser):
        from kernel.runtime.cli import run_declared
        code = run_declared(argv)
        if code is not None:
            return code
    argv = _take_resource(argv)
    args = parser.parse_args(argv)
    command = getattr(args, "command", argv[0])
    try:
        args.func(args)
    except KeyboardInterrupt:
        raise
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if code != 0:
            _auto_log_cli_failure(command, argv, f"exited with code {code}")
        raise
    except Exception as e:
        _auto_log_cli_failure(command, argv, f"{type(e).__name__}: {e}")
        raise
    return 0


def _commands(parser: argparse.ArgumentParser) -> set[str]:
    return set(next(action for action in parser._actions if action.dest == "command").choices)


def _take_resource(argv: list[str]) -> list[str]:
    """`./bob <command> --resource NAME`: the account this command is for, when not the chat's default
    (kernel.runtime.cli.pick_resource). `./bob run` reads its own --resource."""
    if argv[0] == "run":
        return argv
    from kernel.runtime.cli import ENV_RESOURCE, _split_option

    rest, name = _split_option(argv, "--resource")
    if name:
        os.environ[ENV_RESOURCE] = name
    return rest


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["build_parser", "main", "_COMMAND_MAP"]
