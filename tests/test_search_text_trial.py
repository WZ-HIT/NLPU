import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

try:
    import numpy as np
    from experiment.test_intention import search_text_trial as t
except ModuleNotFoundError as error:
    if error.name != 'numpy':
        raise
    np = t = None


@unittest.skipIf(np is None, 'Optional offline fitting dependency numpy is unavailable')
class TextOnlyTrialTests(unittest.TestCase):
    def test_dynamic_inputs_rejected(self):
        for path in ['/data2/test-trace/example.json', str(t.PREVIOUS / 'graphs/base.json.gz'),
                     '/cache/graph-seal.json', '/materials/.dynamic.sqlite3']:
            with self.assertRaises(RuntimeError):
                t.check_path(path)
        t.check_path(t.PREVIOUS / 'features/repo/base/test.npz')

    def test_fresh_fits_exclude_held_repository(self):
        data = []
        for repo in ('a', 'b', 'c', 'd'):
            for base in range(5):
                data.append({'task_id': f'{repo}-{base}', 'repo': repo, 'base_sha': str(base),
                             'ids': [str(i) for i in range(9)], 'x': np.ones((9, 10)),
                             'eligible': np.ones(9, dtype=bool), 'gold': np.arange(9) == 0, 'gold_count': 1})
        calls = []

        def fitted(training, validation, seed):
            calls.append((training, validation))
            return {'weights': [1.] * 10, 'function_evaluations': 1}

        with tempfile.TemporaryDirectory() as directory, patch.object(t, 'ROOT', Path(directory)), \
                patch.object(t, 'fit', fitted), patch.object(t, 'progress'):
            result = t.fit_all(data)
        self.assertEqual(len(calls), 4)
        self.assertEqual(set(result['summary']), {'uniform', 'B0', 'learned'})
        for held, (training, validation) in zip(sorted(result['models']), calls):
            self.assertTrue(all(row['repo'] != held for row in training + validation))
            self.assertFalse({(row['repo'], row['base_sha']) for row in training} &
                             {(row['repo'], row['base_sha']) for row in validation})
            self.assertTrue(result['models'][held]['fresh_fit'])

    def test_independent_metric_verifier(self):
        row = {'prediction': ['b', 'a'], 'gold': 1}
        for k in (8, 20, 100):
            row.update({f'hits{k}': 1, f'returned{k}': 2, f'recall{k}': 1.,
                        f'ndcg{k}': 1 / np.log2(3)})
        t.verify_row(row, {'a'})
        row['hits8'] = 0
        with self.assertRaises(AssertionError):
            t.verify_row(row, {'a'})


if __name__ == '__main__':
    unittest.main()
