"""The plugin's one entry point: `python run.py <command> [--option value ...]` (package.yaml commands)."""

from __future__ import annotations

import argparse
import sys

from tools import summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run.py")
    commands = parser.add_subparsers(dest="command", required=True)
    summarise = commands.add_parser("summarise", help="total and average of the value column")
    summarise.add_argument("--table", required=True, help="the CSV to read")
    summarise.add_argument("--out", required=True, help="the folder to save results in (Bob's data folder)")
    summarise.add_argument("--period", default="", help="YYYY-MM-DD..YYYY-MM-DD; every row when left out")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "summarise":
            print(summary.summarise(args.table, args.out, args.period))
    except summary.SummaryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
