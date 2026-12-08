"""Host-only B2 publication reassessment; never edits the frozen execution root.

Phase one seals all 90 decisions without labels. Phase two reads the frozen host
metric document and independently scores the sealed predictions. This migration
uses witnessed v1 publications; it cannot manufacture v2 Agent receipts retroactively.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'sdd-bench/scrapy-sdd'))
from batch.core import BatchError, canonical_sha256, sha256_file
from batch.public_detect import contract
from batch.stages import _file_manifest, _verify_initial_detect_workspace
from batch.testcase_metrics import measure, summarize

POLICY = 'published-result-v1-historical-migration'


def read(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected regular source file: ' + str(path))
    return json.loads(path.read_text())


def write_new(path, value):
    if path.exists():
        raise ValueError('Refusing to overwrite: ' + str(path))
    contract.atomic_json(path, value)


def witness(log):
    for number, line in enumerate(log.read_text().splitlines(), 1):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get('item', {})
        if event.get('type') != 'item.completed' or item.get('type') != 'command_execution' or item.get('exit_code') != 0:
            continue
        if 'contract.py finalize ' not in item.get('command', ''):
            continue
        # A single shell tool call may run save and finalize, returning JSONL.
        for output in item.get('aggregated_output', '').splitlines():
            try:
                result = json.loads(output)
            except ValueError:
                continue
            if isinstance(result, dict) and result.get('status') == 'PUBLISHED' and result.get('formal_output_written') is True:
                return {'line': number, 'event_sha256': canonical_sha256(event)}
    raise ValueError('NO_SUCCESSFUL_PUBLISH_WITNESS')


def verify_execution_seal(execution):
    seal = read(execution / 'seal.json')
    payload = dict(seal); digest = payload.pop('seal_sha256')
    if canonical_sha256(payload) != digest:
        raise ValueError('EXECUTION_SEAL_CHANGED')
    entries, _ = _file_manifest(execution)
    entries = [entry for entry in entries if entry['path'] != 'seal.json']
    if canonical_sha256(entries) != seal['files_manifest_sha256'] or len(entries) != seal['file_count']:
        raise ValueError('EXECUTION_BUNDLE_CHANGED')


def select(source, destination):
    """Uniform acceptance pass. No metrics, labels, raw PRs or gold are opened."""
    source = source.resolve(); execution_root = source / 'execution-root'
    plan = read(source / 'plan.json')
    terminal = read(source / 'terminal.json')
    reference = read(source / 'prepared-groups.json')['B2']
    prepared_path = Path(reference['manifest'])
    if sha256_file(prepared_path) != reference['sha256']:
        raise ValueError('PREPARED_MANIFEST_CHANGED')
    prepared = read(prepared_path)
    targets = prepared['targets']
    identities = {(t['task_id'], t['method']) for t in targets}
    if len(targets) != 90 or len(identities) != 90 or identities != {(t['task_id'], t['method']) for t in plan['targets']}:
        raise ValueError('FULL_90_TARGET_SCOPE_REQUIRED')
    ledger_path = prepared_path.parent / 'ledger.jsonl'
    if sha256_file(ledger_path) != terminal['ledgers']['B2']:
        raise ValueError('TERMINAL_LEDGER_CHANGED')
    originals = {str(p): sha256_file(p) for p in [source / 'plan.json', source / 'terminal.json',
        source / 'ledger.sqlite3', source / 'completion.json', prepared_path, ledger_path]}
    rows = []
    for target in targets:
        task, method = target['task_id'], target['method']
        previous = terminal['targets']['B2:' + task + ':' + method]
        if previous['state'] not in {'DETECT_SEALED', 'FAILED', 'BLOCKED'}:
            raise ValueError('NONTERMINAL_SOURCE')
        task_path = execution_root / target['task_manifest']['path']
        task_root = task_path.parent
        execution = task_root / 'runs' / method / 'detect/executions' / target['run_id'] / 'attempt-1'
        planning = task_root / 'runs' / method / 'detect/planning-artifacts'
        workspace = task_root / 'runs' / method / 'detect/workspace'
        row = {'task_id': task, 'method': method, 'base_sha': target['base_sha'],
               'run_id': target['run_id'], 'attempt': 1, 'original_state': previous['state'],
               'accepted': False, 'candidates': None, 'evidence': {},
               'original_process_detail': previous['detail']}
        evidence = [task_path, task_root / 'initial-workspaces.json', execution / 'agent.jsonl',
                    execution / 'rendered-compose.yaml', execution / 'public-runtime-manifest.json']
        if (execution / 'token-usage.json').is_file():
            evidence.append(execution / 'token-usage.json')
        try:
            if sha256_file(task_path) != target['task_manifest']['sha256'] or read(task_path)['baseline']['base_sha'] != target['base_sha']:
                raise ValueError('TASK_BINDING_CHANGED')
            _verify_initial_detect_workspace(task_root, method, workspace)
            runtime = task_root / 'runtime-inputs' / (method + '-detect-' + target['run_id'])
            recorded = read(execution / 'public-runtime-manifest.json')
            files, digest = _file_manifest(runtime)
            if files != recorded['files'] or digest != recorded['manifest_sha256']:
                raise ValueError('PUBLIC_RUNTIME_CHANGED')
            evidence.extend(runtime / item['path'] for item in recorded['files'])
            if previous['state'] == 'DETECT_SEALED':
                verify_execution_seal(execution)
                manifest_path = execution / 'detection-manifest.json'
                manifest = read(manifest_path); payload = dict(manifest); seal = payload.pop('seal')
                if canonical_sha256(payload) != seal['payload_sha256']:
                    raise ValueError('DETECTION_SEAL_CHANGED')
                if (manifest['task_id'], manifest['method'], manifest['base_sha'], manifest['producer']['run_id']) != (task, method, target['base_sha'], target['run_id']):
                    raise ValueError('SEALED_TASK_BINDING_CHANGED')
                if manifest['task_input_sha256'] != sha256_file(task_root / 'experiment-inputs/task.md'):
                    raise ValueError('TASK_INPUT_CHANGED')
                candidates = manifest['candidates']
                evidence.extend([manifest_path, execution / 'seal.json'])
                row['acceptance'] = 'ORIGINAL_SEAL_VERIFIED'
            else:
                state_path = contract.progress_file(planning)
                draft_path = planning / 'detection-draft.json'
                evidence.extend(p for p in [state_path, draft_path] if p.is_file())
                state = read(state_path); draft = read(draft_path)
                if state.get('phase') != 'PUBLISHED' or state.get('pending') or state.get('draft') != draft:
                    raise ValueError('NO_COMPLETE_PUBLICATION')
                validation = state.get('validation_result', {})
                if not validation.get('structure_valid') or validation.get('identity_valid') is not True:
                    raise ValueError('ORIGINAL_PUBLICATION_NOT_VALIDATED')
                if any(validation.get(k) != v for k, v in recorded['contract'].items()):
                    raise ValueError('ORIGINAL_VALIDATOR_MISMATCH')
                check = contract.validate(draft, workspace, 'testcase-v1')
                if not check['structure_valid'] or check['identity_valid'] is not True:
                    raise ValueError('PUBLICATION_VALIDATION_FAILED')
                row['publication_witness'] = witness(execution / 'agent.jsonl')
                candidates = draft['candidates']
                row['acceptance'] = 'WITNESSED_V1_PUBLICATION'
            row.update(accepted=True, candidates=candidates)
        except (BatchError, OSError, ValueError, KeyError, TypeError) as error:
            if previous['state'] == 'DETECT_SEALED':
                raise ValueError('Cannot drop original sealed evidence: ' + task + ':' + method + ': ' + str(error)) from error
            row['acceptance'] = 'REJECTED'
            row['reason'] = str(error)
        row['evidence'] = {str(p): sha256_file(p) for p in evidence if p.is_file()}
        originals.update(row['evidence'])
        rows.append(row)
    document = {'policy': POLICY, 'source': str(source), 'target_count': 90,
        'created_at': datetime.now(timezone.utc).isoformat(), 'model_requests': 0,
        'labels_read_during_selection': False, 'rows': rows, 'original_files': originals,
        'original_states': dict(Counter(r['original_state'] for r in rows)),
        'accepted': sum(r['accepted'] for r in rows),
        'recovered': sum(r['accepted'] and r['original_state'] != 'DETECT_SEALED' for r in rows)}
    document['selection_sha256'] = canonical_sha256(document)
    write_new(destination / 'sealed-selection.json', document)
    return document


def aggregate(rows):
    result = summarize(rows, 'testcase')
    tp = sum(r['testcase']['tp'] if r['testcase'] else 0 for r in rows)
    fn = sum(r['testcase']['fn'] if r['testcase'] else 0 for r in rows)
    fp = sum(r['testcase']['fp'] if r['testcase'] else len(r['prediction']['testcases']) + len(r['prediction']['invalid']) for r in rows)
    result['all_task_micro'] = {'tp': tp, 'fp': fp, 'fn': fn,
        'precision': tp / (tp + fp) if tp + fp else 0.,
        'recall': tp / (tp + fn) if tp + fn else 0.,
        'f1': 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.}
    result['failures'] = sum(r['state'] == 'FAILED' for r in rows)
    return result


def evaluate(destination):
    """Only sealed selections can enter this host-only label-reading phase."""
    selection = read(destination / 'sealed-selection.json')
    payload = dict(selection); digest = payload.pop('selection_sha256')
    if canonical_sha256(payload) != digest:
        raise ValueError('SELECTION_SEAL_CHANGED')
    source = Path(selection['source'])
    metrics_path = source / 'host-comparison/metrics-B2.json'
    metrics = read(metrics_path)
    content = dict(metrics); metric_hash = content.pop('metric_set_sha256')
    if canonical_sha256(content) != metric_hash:
        raise ValueError('ORIGINAL_METRICS_CHANGED')
    baseline_rows = {(r['task_id'], r['method']): r for r in metrics['rows']}
    rows = []
    for prediction in selection['rows']:
        task = metrics['tasks'][prediction['task_id']]
        if task['base_sha'] != prediction['base_sha']:
            raise ValueError('EVALUATION_BASE_MISMATCH')
        state = 'DETECT_SEALED' if prediction['accepted'] else 'FAILED'
        measured = measure(prediction['candidates'], task['index'], task['labels'], protocol='testcase-v1', state=state)
        old = baseline_rows[(prediction['task_id'], prediction['method'])]
        if prediction['original_state'] == 'DETECT_SEALED' and measured['prediction'] != old['prediction']:
            raise ValueError('ORIGINAL_PREDICTION_CHANGED')
        # Independent set arithmetic verifies both old and new scores.
        gold = set(task['labels']['testcases']); chosen = set(measured['prediction']['testcases'])
        if measured['testcase'] is not None:
            actual = tuple(measured['testcase'][k] for k in ['tp', 'fp', 'fn'])
            expected = (len(chosen & gold), len(chosen - gold) + len(measured['prediction']['invalid']), len(gold - chosen))
            if actual != expected:
                raise ValueError('INDEPENDENT_SCORE_MISMATCH')
        if prediction['original_state'] == 'DETECT_SEALED' and measured['testcase'] != old['testcase']:
            raise ValueError('ORIGINAL_SCORE_CHANGED')
        rows.append({'task_id': prediction['task_id'], 'method': prediction['method'], 'state': state,
                     'original_state': prediction['original_state'], **measured})
    methods = {}
    for method in ['openspec', 'speckit', 'cc-sdd']:
        old = [r for r in metrics['rows'] if r['method'] == method]
        new = [r for r in rows if r['method'] == method]
        methods[method] = {'original': aggregate(old), 'publication_policy': aggregate(new)}
    original_unchanged = all(sha256_file(Path(p)) == digest for p, digest in selection['original_files'].items())
    if not original_unchanged:
        raise ValueError('FROZEN_SOURCE_CHANGED')
    report = {'policy': POLICY, 'selection_sha256': digest, 'source_metrics_sha256': sha256_file(metrics_path),
        'original_files_unchanged': original_unchanged, 'model_requests': 0, 'recovered': selection['recovered'],
        'methods': methods, 'rows': rows,
        'limitations': ['Historical v1 witness migration; no v2 receipt is backdated.',
                       'B21 retains its original B2 inputs; it was not rerun or reevaluated.',
                       'No new SDD quality gate or label-based selection was introduced.',
                       'Agent process anomalies and original usage remain in the source evidence.']}
    write_new(destination / 'results.json', report)
    lines = ['# B2 已发布结果接收重评', '',
        '仅更换宿主接收规则；全部 90 项统一核查，先封存接收名单，再读取原宿主标签。',
        f"恢复 {selection['recovered']} 项；原始 ledger、seal、预测、usage 和指标文件保留。无模型调用。", '',
        '| 方法 | 原失败→新失败 | 原宏 P→新宏 P | 原宏 R→新宏 R | 原宏 F1→新宏 F1 |',
        '|---|---:|---:|---:|---:|']
    for method, values in methods.items():
        a, b = values['original'], values['publication_policy']
        pairs = [f"{a[k]:.2%} → {b[k]:.2%}" for k in ['precision_macro', 'recall_macro', 'f1_macro']]
        lines.append(f"| {method} | {a['failures']} → {b['failures']} | " + ' | '.join(pairs) + ' |')
    lines.extend(['', '恢复项：', '', '| PR | 方法 | 方法数 | TP | FP |', '|---|---|---:|---:|---:|'])
    for row in rows:
        if row['original_state'] != 'DETECT_SEALED' and row['state'] == 'DETECT_SEALED':
            metric = row['testcase']
            lines.append(f"| {row['task_id'].split('pr')[-1]} | {row['method']} | {len(row['prediction']['testcases'])} | {metric['tp'] if metric else 0} | {metric['fp'] if metric else row.get('false_alarm_count', 0)} |")
    lines.extend(['', '主表宏平均每方法仍为 29 个有正目标 PR，失败保留分母；PR8067 单列，误报计入全任务微平均。',
        '历史发布凭日志成功回执、progress 与正式文件一致性、原验证器信息和冻结源码核验；没有追补 v2 发布凭证。',
        'B21 保留原首轮输入及结果。本重评不证明模型定位能力变化，也不单独证明 SDD 规格完整。',
        '', '完整逐项接收证据见 sealed-selection.json；方法级宏／微指标和逐项得分见 results.json。'])
    (destination / 'REPORT.md').write_text('\n'.join(lines) + '\n')
    write_new(destination / 'completion.json', {'status': 'COMPLETE', 'targets': 90,
        'recovered': selection['recovered'], 'original_files_unchanged': True,
        'selection_sha256': selection['selection_sha256'], 'results_sha256': sha256_file(destination / 'results.json')})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError('Use a new reassessment directory')
    if args.output.resolve().is_relative_to(args.source.resolve()):
        raise ValueError('Reassessment output must be outside the frozen source')
    args.output.mkdir(parents=True)
    shutil.copyfile(__file__, args.output / 'published_reassessment.py')
    select(args.source, args.output)
    report = evaluate(args.output)
    print(json.dumps({'status': 'COMPLETE', 'recovered': report['recovered'], 'output': str(args.output)}))


if __name__ == '__main__':
    main()
