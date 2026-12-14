"""Host reassessment must seal selection before reading any scoring document."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiment.test_intention import published_reassessment as reassessment


class ReassessmentTests(unittest.TestCase):
    def test_publication_witness_requires_successful_finalize(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'agent.jsonl'
            item = {'type': 'command_execution', 'command': 'contract.py finalize --directory /plan',
                    'exit_code': 0, 'aggregated_output': json.dumps({'status': 'PUBLISHED', 'formal_output_written': True})}
            event = {'type': 'item.completed', 'item': item}
            path.write_text(json.dumps(event) + '\n')
            self.assertEqual(reassessment.witness(path)['line'], 1)
            combined = dict(item, aggregated_output='{"status":"DRAFT_SAVED","formal_output_written":false}\n' + item['aggregated_output'] + '\n')
            path.write_text(json.dumps(dict(event, item=combined)) + '\n')
            self.assertEqual(reassessment.witness(path)['line'], 1)
            for changes in [{'exit_code': 2}, {'command': 'echo PUBLISHED'},
                            {'aggregated_output': '{"status":"PUBLISHED","formal_output_written":false}'}]:
                path.write_text(json.dumps(dict(event, item=dict(item, **changes))) + '\n')
                with self.assertRaisesRegex(ValueError, 'NO_SUCCESSFUL_PUBLISH_WITNESS'):
                    reassessment.witness(path)

    def test_changed_selection_seal_rejects_before_host_metrics_are_opened(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            selection = {'selection_sha256': 'invalid', 'source': '/must-not-open-labels'}
            path = destination / 'sealed-selection.json'
            path.write_text(json.dumps(selection))
            original = reassessment.read
            calls = []
            def tracked(source):
                calls.append(source)
                return original(source)
            with patch.object(reassessment, 'read', side_effect=tracked):
                with self.assertRaisesRegex(ValueError, 'SELECTION_SEAL_CHANGED'):
                    reassessment.evaluate(destination)
            self.assertEqual(calls, [path])

    def test_empty_positive_prediction_stays_zero_and_no_gold_fp_enters_micro(self):
        rows = [{'state': 'DETECT_SEALED', 'status': 'OK',
                 'prediction': {'testcases': [], 'invalid': []},
                 'testcase': {'tp': 0, 'fp': 0, 'fn': 2, 'predicted_count': 0, 'gold_count': 2,
                              'invalid_count': 0, 'precision': 0., 'recall': 0., 'f1': 0.}},
                {'state': 'DETECT_SEALED', 'status': 'NO_POSITIVE_GOLD',
                 'prediction': {'testcases': ['tests/test_a.py::test_a'], 'invalid': []}, 'testcase': None}]
        result = reassessment.aggregate(rows)
        self.assertEqual(result['scored_count'], 1)
        self.assertEqual(result['recall_macro'], 0.)
        self.assertEqual(result['all_task_micro']['fp'], 1)
        self.assertEqual(result['all_task_micro']['fn'], 2)


if __name__ == '__main__':
    unittest.main()
