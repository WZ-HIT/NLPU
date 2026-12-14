import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch
from experiment.test_intention import b2_experiment as g, b2_materials as materials

ROOT = Path(__file__).resolve().parents[1]


class B2Tests(unittest.TestCase):
    def test_schedule_is_90_new_targets_only(self):
        original = {'targets': [dict(group=group, task_id=f'p{p}', pr=p, method=m,
                                      pilot=True, base_sha=str(p))
                                 for p in range(30) for m in g.full.METHODS for group in ('B0', 'B1')]}
        rows = g.schedule(original)
        self.assertEqual(len(rows), 90)
        self.assertEqual({r['group'] for r in rows}, {'B2'})
        self.assertFalse(any(r['pilot'] for r in rows))
        self.assertEqual(len({(r['task_id'], r['method']) for r in rows}), 90)

    def test_zero_weight_preserves_matching_and_original_snippet(self):
        source = (ROOT / 'experiment/test_intention/search_view.py').read_text()
        weights = dict.fromkeys(materials.FIELDS, 1.)
        weights.update(path=0., identity=1.7)
        changed, original, updated = materials.weighted_source(source, weights)
        old, new = types.ModuleType('old'), types.ModuleType('new')
        exec(compile(source, 'old', 'exec'), old.__dict__)
        exec(compile(changed, 'new', 'exec'), new.__dict__)
        fields = [{'field': 'path', 'ref': '/path', 'text': 'needle', 'origin': 'saved'}]
        doc = {'id': 'test', 'path': 'needle', 'fields': fields, 'vectors': old.vectorize(fields)}
        stats = old.statistics([doc])
        eligible, hits = new.matches(doc, ['needle'])
        self.assertTrue(eligible)
        self.assertEqual(new.score(doc, ['needle'], hits, stats, 'field-bm25-v1'), 0.)
        record = {'intention': None, 'card': {'status': 'STATIC_ONLY'}}
        self.assertEqual(old.short_row(doc, hits, 0, record), new.short_row(doc, hits, 0, record))
        self.assertEqual(new.PREVIEW_WEIGHTS, original)
        self.assertEqual(new.WEIGHTS, updated)
        fields[0]['field'] = 'identity'
        doc['vectors'] = old.vectorize(fields)
        stats = old.statistics([doc])
        _, hits = old.matches(doc, ['needle'])
        self.assertAlmostEqual(new.score(doc, ['needle'], hits, stats, 'field-bm25-v1'),
                               old.score(doc, ['needle'], hits, stats, 'field-bm25-v1') * 1.7 / 8)

    def test_no_scoring_before_all_90_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            g.full.write(output / 'terminal.json', {'targets': {}})
            with patch.object(g.full, 'prepared', side_effect=AssertionError('No gold before terminal barrier')):
                with self.assertRaisesRegex(ValueError, '90'):
                    g.compare(output)

    def test_dispatch_requires_exact_B2_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            root = output / 'execution-root'
            root.mkdir()
            g.full.write(output / 'authorization.json', {'status': 'PREPARATION_ONLY'})
            with patch.object(g, 'PROJECT', root), patch.object(g.full, 'run') as run:
                with self.assertRaises(AssertionError):
                    g.run(output)
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
