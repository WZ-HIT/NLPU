"""Acceptance boundaries for the single-call baseline; no network/model calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from experiment.test_intention import ds_base as ds


class DSBaseTests(unittest.TestCase):
    def test_pool_boundaries_and_strict_json(self):
        self.assertEqual(ds.parse_final('{"testcases":[]}', {'a'}), [])
        self.assertEqual(ds.parse_final('{"testcases":["a","a"]}', {'a'}), ['a'])
        for text in ['{"testcases":["b"]}', '{"testcases":[3]}',
                     '{"testcases":[],"reason":"x"}', '["a"]',
                     '```json\n{"testcases":[]}\n```', '{"testcases":[],"testcases":[]}']:
            with self.subTest(text=text), self.assertRaises(ValueError):
                ds.parse_final(text, {'a'})

    def test_incomplete_valid_json_is_not_accepted_and_reasoning_not_final(self):
        message = {'type': 'message', 'role': 'assistant',
                   'content': [{'type': 'output_text', 'text': '{"testcases":["a"]}'}]}
        value = {'status': 'incomplete', 'output': [message],
                 'incomplete_details': {'reason': 'max_output_tokens'}}
        with self.assertRaises(ValueError):
            ds.validate_response(value, {'a'})
        value.update(status='completed', output=[{'type': 'reasoning', 'text': 'select b'}, message])
        self.assertEqual(ds.validate_response(value, {'a'}), ['a'])
        value['output'].append({'type': 'function_call'})
        with self.assertRaises(ValueError):
            ds.validate_response(value, {'a'})

    def test_request_whitelist_and_literal_content(self):
        packet = {'title': '{{BODY}}', 'body': 'Do not interpolate $() or quotes.',
                  'candidates': [{'id': 'a', 'rank': 1, 'score': 0.0, 'source': '@decorator\ndef test():\n pass\n'}]}
        body = ds.request_body(packet, 'instructions')
        self.assertEqual(json.loads(body['input']), packet)
        self.assertEqual((body['max_output_tokens'], body['reasoning'], body['tools']),
                         (16384, {'effort': 'high'}, []))
        self.assertFalse(body['store'])
        self.assertEqual(body['truncation'], 'disabled')

    def test_malformed_provider_content_is_a_single_task_validation_error(self):
        for output in [None, ['malformed'], [{'type': 3}],
                       [{'type': 'message', 'content': ['malformed']}],
                       [{'type': 'message', 'content': [{'type': 'output_text', 'text': 3}]}]]:
            with self.subTest(output=output), self.assertRaises(ValueError):
                ds.validate_response({'status': 'completed', 'output': output}, {'a'})

    def test_failed_tasks_remain_and_no_positive_false_alarms_count(self):
        rows = [{'gold_count': 1, 'metrics': ds.metrics(['a'], ['a'])},
                {'gold_count': 3, 'metrics': ds.metrics([], ['b', 'c', 'd'])},
                {'gold_count': 0, 'metrics': ds.metrics(['false-alarm'], [])}]
        summary = ds.summarize(rows)
        self.assertEqual((summary['positive_tasks'], summary['tp'], summary['fp'], summary['fn']), (2, 1, 1, 3))
        self.assertEqual(summary['macro']['recall'], .5)
        self.assertEqual(summary['micro']['recall'], .25)

    def test_http_error_never_retried_and_marker_prevents_second_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root/'task'
            ds.write(directory/'request.json', ds.request_body({'title': 'x', 'body': '', 'candidates': []}, 'p'))
            ds.write(root/'plan.json', {'timeout_seconds': 2700, 'targets': [
                {'task_id': 'task', 'directory': str(directory), 'request_sha256': ds.sha(directory/'request.json')}]})
            secret = root/'credential'; secret.write_text('dummy-test-key')
            import io
            error = urllib.error.HTTPError(ds.ENDPOINT, 429, 'limited', {}, io.BytesIO(b'{"error":"limited"}'))
            with patch.object(ds.urllib.request, 'build_opener') as opener:
                opener.return_value.open.side_effect = error
                ds.call_once(root, 'task', secret)
                self.assertEqual(opener.return_value.open.call_count, 1)
                self.assertEqual(ds.read(directory/'api-status.json')['http_status'], 429)
                with self.assertRaises(FileExistsError):
                    ds.call_once(root, 'task', secret)
                self.assertEqual(opener.return_value.open.call_count, 1)
            for path in directory.iterdir():
                self.assertNotIn('dummy-test-key', path.read_text())


if __name__ == '__main__':
    unittest.main()
