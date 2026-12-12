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
from kernel.memory.search import search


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

    def test_evidence_survives_restart_and_reaggregation_and_search_recalls_it(self):
        decision = self.record()
        original = self.path.read_bytes()
        self.path.write_text('replacement')
        recalled = records.get(self.root, self.account, decision['decision_id'])
        self.assertEqual(read(self.root, self.account, recalled['evidence'][0]['sha256']), original)
        found = search(self.root, self.account, 'Efficiency', kind='decision')
        self.assertEqual(found[0]['path'], 'decision:' + decision['decision_id'])
        with self.assertRaisesRegex(ValueError, 'not found'):
            records.get(self.root, '999', decision['decision_id'])


    def test_search_handles_hosted_shared_wiki_links(self):
        shared = self.root / 'shared' / 'wiki' / self.account
        shared.mkdir(parents=True)
        (shared / 'report.md').write_text('Unique report evidence')
        (shared / 'T3-final.yml').write_text(f'customer_id: "{self.account}"\nchanges: []\n')
        state = self.root / 'conversation-state'
        state.mkdir()
        (state / 'wiki').symlink_to(shared.parent, target_is_directory=True)
        found = search(state, self.account, 'T3', kind='action')
        self.assertEqual(found[0]['path'], f'wiki/{self.account}/T3-final.yml')
        self.assertTrue((state / found[0]['path']).is_file())
        self.assertEqual(search(state, self.account, 'Unique')[0]['path'], f'wiki/{self.account}/report.md')

    def test_proposal_search_excludes_foreign_malformed_and_external_files(self):
        directory = self.root / 'wiki' / self.account / 'action-items'
        directory.mkdir(parents=True)
        (directory / 'T3-foreign.yaml').write_text('customer_id: "999"\nchanges: []\n')
        (directory / 'T3-invalid.yaml').write_text('changes: [')
        (directory / 'T3-not-a-plan.yaml').write_text('message: notes\n')
        foreign = self.root / 'wiki' / '999'
        foreign.mkdir()
        (foreign / 'T3.md').write_text('T3 foreign account')
        escaped = self.root / 'T3-outside.yaml'
        escaped.write_text(f'customer_id: "{self.account}"\nchanges: []\n')
        (directory / 'T3-external.yaml').symlink_to(escaped)
        self.assertEqual(search(self.root, self.account, 'T3'), [])


    def test_recall_filters_entities_before_applying_the_limit(self):
        first = self.record()
        second = self.record()
        with records.database(self.root, self.account) as connection:
            other = dict(second, entities=['2'])
            connection.execute('UPDATE decisions SET record=? WHERE id=?', (json.dumps(other), second['decision_id']))
        found = records.recent(self.root, self.account, limit=1, entities=('1',))
        self.assertEqual(found[0]['decision_id'], first['decision_id'])



