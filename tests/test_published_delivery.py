"""Publication is the delivery boundary; simulated Agent exits never call a model."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / 'sdd-bench/scrapy-sdd'
sys.path.insert(0, str(BENCH))
from batch import stages
from batch.core import BatchError
from batch.public_detect import contract


class PublishedDeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.task = self.root / 'task'
        self.workspace = self.task / 'runs/openspec/detect/workspace'
        (self.workspace / 'tests').mkdir(parents=True)
        self.source = self.workspace / 'tests/test_a.py'
        self.source.write_text('def test_a():\n    assert True\n')
        self.planning = self.task / 'runs/openspec/detect/planning-artifacts'
        self.planning.mkdir()
        self.output = self.task / 'runs/openspec/detect/executions/run-1/attempt-1'
        self.manifest = self.task / 'task.json'
        self.manifest.write_text('{}')
        (self.task / 'experiment-inputs').mkdir()
        (self.task / 'experiment-inputs/task.md').write_text('Original task')
        self.bench = self.root / 'bench'
        shutil.copytree(BENCH / 'batch/public_detect', self.bench / 'batch/public_detect',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copytree(BENCH / 'schemas', self.bench / 'schemas')
        runtime = self.bench / 'environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates'
        catalog = runtime / 'model-catalogs/deepseek-flash/models.json'
        catalog.parent.mkdir(parents=True)
        catalog.write_text('{}')
        self.draft = {'candidates': [{'path': 'tests/test_a.py', 'symbols': ['test_a'], 'reason': 'Task requires content update'}]}

    def publish(self, draft=None, context=None):
        contract.save_draft(self.planning, self.draft if draft is None else draft, [])
        return contract.finalize(self.planning, self.workspace, context=context)

    def run_stage(self, *, code=1, timeout=False, publish=True, draft=None,
                  tamper=False, modify_source=False, wrong_context=False, cleanup_code=0, modify_input=False):
        def docker(args, **kwargs):
            if 'config' in args:
                return subprocess.CompletedProcess(args, 0, 'services: {}\n', '')
            if 'run' in args:
                context = json.loads((self.output / 'publication-context.json').read_text())
                if wrong_context:
                    context['base_sha'] = 'b' * 40
                if publish:
                    self.publish(draft, context)
                else:
                    contract.save_draft(self.planning, self.draft, [])
                if tamper:
                    (self.planning / 'detection-draft.json').write_text('{"candidates": []}')
                if modify_source:
                    self.source.write_text('def test_a():\n    assert False\n')
                if modify_input:
                    (self.task / 'experiment-inputs/task.md').write_text('Changed task')
                log = json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 2}}) if code == 0 else json.dumps({
                    'type': 'turn.failed', 'error': {'message': 'shared rollout token budget exhausted' if code == 1 else 'Process terminated'}})
                if timeout:
                    raise subprocess.TimeoutExpired(args, 2820, output=(log + '\n').encode(), stderr=b'timeout')
                return subprocess.CompletedProcess(args, code, log + '\n', '')
            return subprocess.CompletedProcess(args, cleanup_code if 'down' in args else 0, '', '')
        task = {'task_id': 'task', 'baseline': {'base_sha': 'a' * 40}}
        with patch.object(stages, '_task_context', return_value=(task, self.task, 'a' * 40)), \
                patch.object(stages, '_preflight_ready'), patch.object(stages.subprocess, 'run', side_effect=docker):
            return stages.detect_targets(task_manifest=self.manifest, method='openspec', run_id='run-1',
                output=self.output, bench=self.bench, repository_root=self.root,
                dry_run=False, localization_protocol='testcase-v1')

    def test_budget_exhaustion_after_publish_keeps_result_and_usage(self):
        self.assertEqual(self.run_stage()['status'], 'SEALED')
        delivery = json.loads((self.output / 'delivery-status.json').read_text())
        self.assertEqual(delivery['status'], 'ACCEPTED')
        self.assertEqual(delivery['process']['returncode'], 1)
        self.assertTrue(delivery['process']['rollout_exhausted'])
        self.assertTrue((self.output / 'token-usage.json').is_file())
        result = json.loads((self.output / 'detection-manifest.json').read_text())
        self.assertEqual(result['candidates'], self.draft['candidates'])

    def test_timeout_after_publish_keeps_result(self):
        self.assertEqual(self.run_stage(timeout=True)['status'], 'SEALED')
        process = json.loads((self.output / 'agent-process.json').read_text())
        self.assertTrue(process['timed_out'])
        self.assertEqual(process['returncode'], 124)

    def test_empty_publication_is_accepted_after_abnormal_exit(self):
        self.assertEqual(self.run_stage(code=137, draft={'candidates': []})['status'], 'SEALED')
        self.assertEqual(json.loads((self.output / 'detection-manifest.json').read_text())['candidates'], [])

    def test_normal_exit_after_publish_is_accepted(self):
        self.assertEqual(self.run_stage(code=0)['status'], 'SEALED')

    def test_draft_without_publish_is_not_recovered(self):
        with self.assertRaises(BatchError):
            self.run_stage(publish=False)
        self.assertFalse((self.task / 'runs/openspec/update/sealed-input').exists())

    def test_wrong_base_cannot_be_accepted(self):
        with self.assertRaises(BatchError) as error:
            self.run_stage(wrong_context=True)
        self.assertEqual(error.exception.code, 'INVALID_PUBLICATION')

    def test_tampered_result_is_rejected(self):
        with self.assertRaises(BatchError):
            self.run_stage(tamper=True)
        self.assertFalse((self.task / 'runs/openspec/update/sealed-input').exists())

    def test_source_modification_is_still_rejected(self):
        with self.assertRaises(BatchError) as error:
            self.run_stage(modify_source=True)
        self.assertEqual(error.exception.code, 'DETECT_CODE_MODIFIED')

    def test_changed_task_input_is_rejected(self):
        with self.assertRaises(BatchError) as error:
            self.run_stage(modify_input=True)
        self.assertEqual(error.exception.code, 'INVALID_PUBLICATION')

    def test_unconfirmed_shutdown_is_not_sealed(self):
        with self.assertRaises(BatchError) as error:
            self.run_stage(cleanup_code=1)
        self.assertEqual(error.exception.code, 'AGENT_CLEANUP_FAILED')

    def test_recovery_accepts_committed_failed_turn_without_running_agent(self):
        with self.assertRaises(BatchError):
            self.run_stage(cleanup_code=1)
        lock = {'workspaces': [{'method': 'openspec',
                'initial_workspace_sha256': stages._workspace_content_sha256(self.workspace)}]}
        (self.task / 'initial-workspaces.json').write_text(json.dumps(lock))
        context = json.loads((self.output / 'publication-context.json').read_text())
        (self.output / 'agent-cleanup.json').write_text(json.dumps({
            'returncode': 0, 'stopped': True, 'context_sha256': stages.canonical_sha256(context)}))
        task = {'task_id': 'task', 'baseline': {'base_sha': 'a' * 40}}
        with patch.object(stages, '_task_context', return_value=(task, self.task, 'a' * 40)), \
                patch.object(stages, '_preflight_ready'), patch.object(stages, '_run_compose_agent') as agent:
            result = stages.detect_targets(task_manifest=self.manifest, method='openspec', run_id='run-1',
                output=self.output, bench=self.bench, repository_root=self.root,
                dry_run=False, recover_existing=True, localization_protocol='testcase-v1')
        self.assertEqual(result['status'], 'SEALED')
        agent.assert_not_called()

    def test_recovery_rejects_unconfirmed_shutdown(self):
        with self.assertRaises(BatchError):
            self.run_stage(cleanup_code=1)
        task = {'task_id': 'task', 'baseline': {'base_sha': 'a' * 40}}
        with patch.object(stages, '_task_context', return_value=(task, self.task, 'a' * 40)), \
                patch.object(stages, '_preflight_ready'), patch.object(stages, '_run_compose_agent') as agent:
            with self.assertRaises(BatchError) as error:
                stages.detect_targets(task_manifest=self.manifest, method='openspec', run_id='run-1',
                    output=self.output, bench=self.bench, repository_root=self.root,
                    dry_run=False, recover_existing=True, localization_protocol='testcase-v1')
        self.assertEqual(error.exception.code, 'AGENT_CLEANUP_FAILED')
        agent.assert_not_called()

    def test_publication_is_final_and_repeated_finalize_is_idempotent(self):
        first = self.publish()
        second = contract.finalize(self.planning, self.workspace)
        self.assertEqual(first['receipt_sha256'], second['receipt_sha256'])
        with self.assertRaisesRegex(ValueError, 'PUBLICATION_ALREADY_COMMITTED'):
            contract.save_draft(self.planning, {'candidates': []}, [])

    def test_crash_before_receipt_is_not_publication(self):
        original = contract.atomic_json
        def interrupted(path, value):
            if path == contract.publication_file(self.planning):
                raise InterruptedError('before commit marker')
            return original(path, value)
        with patch.object(contract, 'atomic_json', side_effect=interrupted):
            with self.assertRaises(InterruptedError):
                self.publish()
        with self.assertRaisesRegex(ValueError, 'PUBLICATION_INCOMPLETE'):
            contract.read_publication(self.planning, self.workspace)
        self.assertEqual(contract.finalize(self.planning, self.workspace)['status'], 'PUBLISHED')

    def test_receipt_cannot_be_reused_for_other_task_method_attempt_or_base(self):
        context = {'task_id': 'task', 'method': 'openspec', 'attempt': 'run-1/attempt-1',
                   'base_sha': 'a' * 40, 'localization_protocol': 'testcase-v1'}
        self.publish(context=context)
        for field in ['task_id', 'method', 'attempt', 'base_sha']:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'PUBLICATION_CONTEXT_MISMATCH'):
                contract.read_publication(self.planning, self.workspace, context=dict(context, **{field: 'different'}))

    def test_invalid_identity_does_not_publish(self):
        draft = {'candidates': [{'path': 'tests/test_a.py', 'symbols': ['test_missing'], 'reason': 'Invalid name'}]}
        self.assertEqual(self.publish(draft)['status'], 'VALIDATION_FAILED')
        self.assertFalse(contract.publication_file(self.planning).exists())


if __name__ == '__main__':
    unittest.main()
