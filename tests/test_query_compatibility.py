"""Exercise registered CLI/data contracts without contacting Google Ads."""
import argparse
import contextlib
import csv
import datetime as dt
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lib.bob.cli import build_parser as bob_parser


class QueryCompatibilityTests(unittest.TestCase):
    def test_literal_date_works_through_cli_and_registered_resolver(self):
        from kernel.dates import resolve_period_dates
        from lib.bob.mcp.server import bob_resolve_dates
        day = dt.date(2026, 11, 18)
        self.assertEqual(resolve_period_dates('2026-11-18'), [(day, day)])
        args = bob_parser().parse_args(['resolve-dates', '--period', '2026-11-18'])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            args.func(args)
        self.assertIn('2026-11-18', output.getvalue())
        self.assertEqual(bob_resolve_dates(period='2026-11-18')['windows'],
                         [{'from': '2026-11-18', 'to': '2026-11-18'}])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            resolve_period_dates('2026-02-30')








