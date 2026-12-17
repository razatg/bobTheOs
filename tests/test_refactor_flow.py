"""Exercise the evidence → decision → review boundary and unsafe proposals."""
import datetime as dt
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from kernel.memory.decisions import records
from kernel.memory.decisions.evidence import read
from kernel.memory.decisions.review import review


def google_measure(account):
    """Decision review's measure, as Google's metric-values run answers it."""
    import argparse
    import contextlib
    import io
    import os
    from unittest.mock import patch
    from packages.google_ads.tools.performance.analysis import metric_values

    def measure(path, start, end, entity, metric, goal):
        out = io.StringIO()
        try:
            with patch.dict(os.environ, {'BOB_RESOURCE_ID': account}), contextlib.redirect_stdout(out):
                metric_values(argparse.Namespace(rows=str(path), from_date=str(start), to_date=str(end),
                                                 entity=json.dumps(entity), metrics=metric, goal=goal or 'installs'))
        except SystemExit as exc:
            raise ValueError(str(exc)) from None
        answer = json.loads(out.getvalue())
        return answer['values'][metric], answer['rows']

    return measure


class EvidenceFlowTests(unittest.TestCase):












    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.account = '1234567890'
        self.source = f'data/processed/{self.account}/campaign-network/{self.account}_2026-09-02_2026-09-08.csv'
        self.path = self.root / self.source
        self.path.parent.mkdir(parents=True)
        self.path.write_text('customer_id,campaign_id,network,cost,installs,impressions,clicks,in_app_conversions\n'
                             f'{self.account},1,Search,100,5,1000,10,2\n'
                             f'{self.account},1,Display,300,15,3000,30,6\n')

    def record(self):
        return records.record(self.root, self.account, {
            'situation': 'Efficiency deteriorated', 'recommendation': 'Hold and inspect lag',
            'prediction': {'metric': 'cpi', 'direction': 'lower', 'baseline': 25, 'days': 7,
                           'entity': {'campaign_id': '1'}, 'review_date': '2026-09-11'},
            'evidence': [{'source': self.source, 'operation': {'grain': 'campaign_network_period'}}]})

    def test_evidence_survives_restart_and_reaggregation(self):
        decision = self.record()
        original = self.path.read_bytes()
        self.path.write_text('replacement')
        recalled = records.get(self.root, self.account, decision['decision_id'])
        self.assertEqual(read(self.root, self.account, recalled['evidence'][0]['sha256']), original)
        with self.assertRaisesRegex(ValueError, 'not found'):
            records.get(self.root, '999', decision['decision_id'])

