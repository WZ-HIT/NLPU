"""Remaining baseline scope, isolated mounts, and no-model execution barriers."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from experiment.test_intention import baseline_remaining as baseline


class RemainingBaselineTests(unittest.TestCase):
    def inventory(self):
        return {'pull_requests': [{'pr_id': pr, 'recorded_base_sha': str(pr)} for pr in range(1, 99)]}

    def blocks(self):
        return [{'prs': list(range(31, 61))}, {'prs': list(range(61, 99))}]

    def test_remaining_scope_preserves_order_and_covers_exactly_original_98(self):
        rows = baseline.schedule(self.inventory(), self.blocks(), list(range(1, 31)))
        self.assertEqual(len(rows), 68)
        self.assertEqual([row['global_order'] for row in rows], list(range(31, 99)))
        self.assertEqual([row['pr'] for row in rows], list(range(31, 99)))
        self.assertTrue(all(row['method'] == 'native' for row in rows))

    def test_duplicates_overlap_and_missing_original_pr_are_rejected(self):
        for change in ['duplicate', 'overlap', 'missing']:
            blocks = self.blocks(); inventory = self.inventory()
            if change == 'duplicate': blocks[0]['prs'][0] = 32
            if change == 'overlap': blocks[0]['prs'][0] = 1
            if change == 'missing': inventory['pull_requests'].pop()
            with self.subTest(change=change), self.assertRaises(ValueError):
                baseline.schedule(inventory, blocks, list(range(1, 31)))

    def test_compose_isolated_base_masks_and_networks(self):
        template = {'services': {'native-detect-agent': {
            'security_opt': ['no-new-privileges:true', 'seccomp=/old/security.json'],
            'volumes': [{'target': target, 'source': '/old', 'read_only': target not in ['/scratch', '/output']}
                        for target in ['/workspace', '/scratch', '/output', '/run/baseline-entrypoint.sh',
                                       '/run/sdd-home/.codex/config.toml', '/home/bench/.codex/model-catalogs/deepseek-flash/models.json']],
            'tmpfs': [], 'networks': {'private': {}}},
            'native-detect-proxy': {'volumes': [{'source': '/old/proxy'}], 'networks': {'private': {}, 'uplink': {}}}},
            'networks': {'private': {'internal': True}, 'uplink': {}}}
        row = {'task_id': 'task-31', 'base_sha': 'base-31', 'order': 1}
        masks = ['/site-packages/scrapy', '/site-packages/scrapy.dist-info']
        document = baseline.make_compose(template, row, Path('/prepared'), 'image:base31', masks)
        agent = document['services']['native-detect-agent']
        mounts = {v['target']: v for v in agent['volumes']}
        self.assertEqual(mounts['/workspace']['source'], '/prepared/execution-root/repositories/base-31')
        self.assertTrue(mounts['/workspace']['read_only'])
        self.assertFalse(mounts['/scratch']['read_only'])
        self.assertTrue(all(':ro,' in mount for mount in agent['tmpfs']))
        self.assertEqual(document['networks']['private']['ipam']['config'][0]['subnet'], '10.241.32.0/24')
        self.assertFalse(any('test-intentions' in v['source'] for v in agent['volumes']))
        self.assertEqual(template['services']['native-detect-agent']['volumes'][0]['source'], '/old')

    def test_workflow_refuses_before_any_model_or_credential_operation(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            (out / 'authorization.json').write_text(json.dumps({'formal_execution_authorized': False}))
            with patch.object(baseline, 'check', return_value={}), \
                    patch.object(baseline.subprocess, 'run') as process, \
                    patch.object(baseline.subprocess, 'check_output') as output:
                with self.assertRaisesRegex(ValueError, 'not authorized'):
                    baseline.workflow(out)
                process.assert_not_called(); output.assert_not_called()
            self.assertFalse((out / 'ledger.sqlite3').exists())

    def test_pending_task_prevents_label_access_and_prediction_sealing(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary)
            targets = [{'task_id': str(n), 'method': 'native'} for n in range(68)]
            with sqlite3.connect(out / 'ledger.sqlite3') as db:
                db.execute('CREATE TABLE targets(key TEXT,state TEXT)')
                db.executemany('INSERT INTO targets VALUES(?,?)',
                    [(baseline.old.key(t), 'PENDING' if n == 0 else 'FAILED') for n, t in enumerate(targets)])
            plan = {'host_only_evaluation': {'raw_path': '/must-not-read-gold'}, 'targets': targets}
            with patch.object(baseline, 'check', return_value=plan), patch.object(baseline, 'read') as read:
                with self.assertRaisesRegex(ValueError, 'must be terminal'):
                    baseline.evaluate(out)
                read.assert_not_called()
            self.assertFalse((out / 'predictions-manifest.json').exists())

    def test_native_final_answer_contract_stays_unchanged(self):
        self.assertEqual(baseline.old.parse_final('{"testcases":[]}'), [])
        self.assertEqual(baseline.old.parse_final('{"testcases":["unknown","unknown"]}'), ['unknown'])
        with self.assertRaises(ValueError): baseline.old.parse_final('{"testcases":[null]}')


if __name__ == '__main__':
    unittest.main()
