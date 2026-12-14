"""B2: fresh B runs with the fitted profile that excludes Scrapy labels."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import sys
import tomllib
from . import first30, matched_completion as full, b2_materials as materials
from .stage_b_bundle import checked

PROJECT = Path(__file__).resolve().parents[2]
PARENT = materials.PARENT
PUBLICATION = materials.OUTPUT
OUTPUT = materials.BASE / 'b2-experiment-20261120-v1'
GROUPS = ('B2',)
VERSION = 'b-fitted-weights-run-v1'
ROUND_LABEL = 'b-weights-b2-20261120-001'


def configure(output):
    full.OUTPUT = output
    full.GROUPS = GROUPS
    full.TOTAL = full.NEW = 90
    full.REUSED = 0


def progress(output, stage, **extra):
    value = {'at': full.now(), 'stage': stage, **extra}
    full.write(output / 'execution-status.json', value)
    print(__import__('json').dumps(value, ensure_ascii=False), flush=True)


def schedule(original):
    rows = [row for row in original['targets'] if row['group'] == 'B0']
    assert len(rows) == 90
    return [dict(row, group='B2', pilot=False, order=i + 1, position=1) for i, row in enumerate(rows)]


def setup(output):
    if output.exists():
        raise ValueError('Use a fresh B2 output')
    if not (PUBLICATION / 'acceptance.json').exists():
        materials.publish()
    accepted = full.read(PUBLICATION / 'acceptance.json')
    assert accepted['status'] == 'PASS' and accepted['base_count'] == 22
    assert accepted['weights'] == materials.fitted_weights()
    previous = full.read(PARENT / 'plan.json')
    prior_completion = full.read(PARENT / 'completion.json')
    assert prior_completion['status'] == 'COMPLETE'
    historical = PARENT / 'host-comparison/results-B0B1.json'
    assert first30.sha(historical) == prior_completion['results_sha256']
    output.mkdir(parents=True)
    progress(output, 'COPYING_B2_RUNTIME_NO_MODELS')
    oldroot = PARENT / 'execution-root'
    root = output / 'execution-root'

    def ignore(directory, names):
        relative = Path(directory).relative_to(oldroot).as_posix()
        excluded = set(names) & {'__pycache__', '.pytest_cache'}
        if relative == 'sdd-bench/scrapy-sdd/batch':
            excluded |= set(names) & {'runs'}
        if relative == 'experiment-artifacts':
            excluded |= set(names)
        return excluded

    shutil.copytree(oldroot, root, ignore=ignore)
    additions = [Path('experiment/test_intention') / name for name in
                 ('b2_experiment.py', 'b2_materials.py', 'b2_workflow.py', 'b2_runtime_probe.py', 'B2_EXPERIMENT_PLAN.md')]
    for relative in additions:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT / relative, target)
    probe = Path('experiment/test_intention/matched_runtime_probe.py')
    shutil.copyfile(PROJECT / 'experiment/test_intention/b2_runtime_probe.py', root / probe)
    allowed = {str(p) for p in additions} | {str(probe)}
    files = {}
    for relative, digest in full.read(PARENT / 'execution-lock.json')['files'].items():
        if '/batch/runs/' in relative or relative.startswith('experiment-artifacts/'):
            continue
        actual = first30.sha(root / relative)
        if relative not in allowed and actual != digest:
            raise ValueError('Frozen B runtime drift: ' + relative)
        files[relative] = actual
    for relative in allowed:
        files[relative] = first30.sha(root / relative)
    artifacts = {}
    for base, reference in accepted['artifacts'].items():
        source = PUBLICATION / 'materials/B2' / base
        assert first30.sha(source / 'manifest.json') == reference['sha256']
        assert checked(source)['material_group'] == 'B'
        destination = root / 'experiment-artifacts/b2/B2' / base
        shutil.copytree(source, destination)
        manifest = destination / 'manifest.json'
        relative = manifest.relative_to(root).as_posix()
        artifacts[base] = {'path': relative, 'sha256': first30.sha(manifest)}
        files[relative] = first30.sha(manifest)
    bench = root / first30.BENCH_REL
    config = full.read(root / previous['configs']['B0'])
    config.update(experiment_id='b-fitted-weights-b2-20261120-v1', prs=previous['prs'],
                  test_intention={'entrypoint': 'test-intentions/README.md', 'artifacts': artifacts})
    config.pop('dynamic_trace', None)
    config_path = bench / 'batch/experiments/b-fitted-weights-b2-20261120-v1.json'
    full.write(config_path, config)
    relative = config_path.relative_to(root).as_posix()
    files[relative] = first30.sha(config_path)
    runtime = root / full.RUNTIME
    common = tomllib.loads((runtime / 'config.toml').read_text())
    profile = tomllib.loads((runtime / 'deepseek-flash.config.toml').read_text())
    assert common['features']['rollout_budget']['limit_tokens'] == 100000
    assert profile['model'] == 'deepseek-flash' and profile['model_reasoning_effort'] == 'high'
    sys.path.insert(0, str(bench))
    from batch import stages
    prompts = {}
    for method in full.METHODS:
        text = stages.detect_prompt(method, 'testcase-v1') + stages.matched_material_prompt('B')
        old = previous['prompts'][method]
        assert first30.sha(oldroot / old['path']) == old['sha256']
        assert text == (oldroot / old['path']).read_text()
        path = root / 'experiment-artifacts/b2-prompts' / (method + '.txt')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        relative_prompt = path.relative_to(root).as_posix()
        files[relative_prompt] = first30.sha(path)
        prompts[method] = {'path': relative_prompt, 'sha256': first30.sha(path)}
    plan = {'version': VERSION, 'created_at': full.now(), 'groups': list(GROUPS),
            'prs': previous['prs'], 'targets': schedule(previous), 'configs': {'B2': relative}, 'prompts': prompts,
            'total_target_count': 90, 'new_target_count': 90, 'reused_target_count': 0,
            'model': 'deepseek-flash', 'effort': 'high', 'rollout_per_target': 100000,
            'timeout_seconds': 2700, 'formal_attempts': 1, 'max_parallel': 3,
            'budget_policy': 'existing_balance_no_topup', 'topup_allowed': False,
            'weights': accepted['weights'], 'weight_profile': accepted['weight_profile'],
            'fit_weights_sha256': accepted['fit_weights_sha256'], 'fit_model_sha256': accepted['fit_model_sha256'],
            'maintenance_weights': 1, 'snippet_priority': 'original B0 weights',
            'runtime_parent': str(PARENT), 'runtime_parent_plan_sha256': first30.sha(PARENT / 'plan.json'),
            'publication': str(PUBLICATION), 'publication_sha256': first30.sha(PUBLICATION / 'acceptance.json'),
            'historical_results': {'path': str(historical), 'sha256': first30.sha(historical)},
            'agent_inputs': 'Frozen B task/base/static TI/source verification; no dynamic shared lists, G menu, diff, gold or context',
            'comparison': 'B2 vs completed B0/B1; sequential historical controls, not simultaneous randomized pairs; all PR primary; exclude PR8017 only secondary',
            'fitting_overlap': 'No Scrapy PR labels used in weight fitting or validation; benchmark remains retrospective'}
    full.write(output / 'plan.json', plan)
    full.write(output / 'reused-rows.json', {'source': str(PARENT / 'plan.json'),
               'source_sha256': first30.sha(PARENT / 'plan.json'), 'groups': {'B2': []}})
    full.write(output / 'execution-lock.json', {'files': files, 'plan_sha256': first30.sha(output / 'plan.json'),
               'pilot_reuse_sha256': first30.sha(output / 'reused-rows.json')})
    full.write(output / 'authorization.json', {'status': 'PREPARATION_ONLY', 'groups': ['B2'], 'target_limit': 90,
               'budget_policy': 'existing_balance_no_topup', 'retries_allowed': False, 'topup_allowed': False,
               'plan_sha256': first30.sha(output / 'plan.json'), 'formal_execution_authorized': False})
    progress(output, 'SETUP_COMPLETE_NO_MODELS', targets=90, bases=22)


def prepare(output):
    plan = full.check(output)
    root, bench = first30.execution_environment(output)
    from batch.rounds import prepare_round
    references = full.read(output / 'prepared-groups.json') if (output / 'prepared-groups.json').exists() else {}
    if 'B2' not in references:
        progress(output, 'PREPARING_NO_MODELS', group='B2')
        manifest = prepare_round(root / plan['configs']['B2'], ROUND_LABEL, root=root)
        assert manifest['target_count'] == 90
        path = bench / 'batch/runs' / manifest['prepared_id'] / 'prepared-round.json'
        references['B2'] = {'prepared_id': manifest['prepared_id'], 'manifest': str(path), 'sha256': first30.sha(path)}
        full.write(output / 'prepared-groups.json', references)
        lock = full.read(output / 'execution-lock.json')
        lock['files'][path.relative_to(root).as_posix()] = first30.sha(path)
        for task in (path.parent / 'tasks').iterdir():
            for item in task.rglob('*'):
                if item.is_file() and item.relative_to(task).parts[0] not in ('runs', 'runtime-inputs') and '__pycache__' not in item.parts:
                    lock['files'][item.relative_to(root).as_posix()] = first30.sha(item)
        full.write(output / 'execution-lock.json', lock)
    progress(output, 'PREPARED_NO_MODELS', targets=90)


def acceptance(output):
    plan, refs, targets = full.prepared(output)
    root, bench = first30.execution_environment(output)
    from .matched_completion_acceptance import probe, workspace_files
    from batch import stages
    prior = full.read(PARENT / 'prepared-groups.json')['B0']
    previous_tasks = Path(prior['manifest']).parent / 'tasks'
    selected, records = {}, []
    for row in plan['targets']:
        _, target = targets[('B2', row['task_id'], row['method'])]
        task = target['task_manifest'].parent
        workspace = task / 'runs' / row['method'] / 'detect/workspace'
        bundle = checked(workspace / 'test-intentions')
        source = PUBLICATION / 'materials/B2' / row['base_sha']
        assert first30.sha(workspace / 'test-intentions/manifest.json') == first30.sha(source / 'manifest.json')
        assert bundle['material_group'] == 'B'
        for relative, digest in bundle['source_files'].items():
            assert first30.sha(workspace / relative) == digest
        prior_task = previous_tasks / row['task_id']
        assert workspace_files(workspace) == workspace_files(prior_task / 'runs' / row['method'] / 'detect/workspace')
        assert first30.sha(task / 'experiment-inputs/task.md') == first30.sha(prior_task / 'experiment-inputs/task.md')
        contract = full.read(workspace / 'test-intentions/field-contract.json')
        assert all(contract['weights'][k] == v for k, v in plan['weights'].items())
        records.append({'group': 'B2', 'task_id': row['task_id'], 'method': row['method'], 'status': 'PASS'})
        selected.setdefault((row['base_sha'], row['method']), (row, target))
    for method, ref in plan['prompts'].items():
        assert (root / ref['path']).read_text() == stages.detect_prompt(method, 'testcase-v1') + stages.matched_material_prompt('B')
    assert len(records) == 90 and len(selected) == 66
    full.write(output / 'prepared-input-verification.json', {'status': 'PASS', 'targets': records,
               'new_targets': 90, 'B0_task_base_SDD_identical': True, 'prompts_identical': True, 'labels_read': False})
    progress(output, 'CONTAINER_PROBES_NO_MODELS', combinations=66)
    with ThreadPoolExecutor(max_workers=3) as pool:
        probes = list(pool.map(lambda pair: probe(output, *pair), selected.values()))
    assert all(r['returncode'] == 0 and r['probe'].get('pass') and r['probe'].get('weights_verified') for r in probes)
    from batch.stages import _verify_initial_detect_workspace
    for _, target in targets.values():
        task = target['task_manifest'].parent
        _verify_initial_detect_workspace(task, target['method'], task / 'runs' / target['method'] / 'detect/workspace')
    full.check(output)
    full.write(output / 'offline-acceptance.json', {'status': 'PASS', 'targets': 90, 'container_combinations': 66,
               'execution_lock_sha256': first30.sha(output / 'execution-lock.json'), 'provider_requests': 0,
               'credential_mounted_in_probes': False, 'source_weights': 'Scrapy held out'})
    progress(output, 'B2_READY_FOR_AUTHORIZED_RUN', targets=90, containers=66)


def run(output):
    if PROJECT.resolve() != (output / 'execution-root').resolve():
        raise ValueError('Use frozen B2 root')
    auth = full.read(output / 'authorization.json')
    assert auth['status'] == 'AUTHORIZED_BY_USER' and auth['formal_execution_authorized'] is True
    assert auth['plan_sha256'] == first30.sha(output / 'plan.json') and auth['groups'] == ['B2']
    assert auth['target_limit'] == 90 and auth['retries_allowed'] is False and auth['topup_allowed'] is False
    progress(output, 'RUNNING_AUTHORIZED_B2')
    full.run(output)
    progress(output, 'ALL_TERMINAL_SCORING_ON_HOST')
    compare(output)


def compare(output):
    terminal = full.read(output / 'terminal.json')
    if len(terminal['targets']) != 90 or any(r['state'] not in full.TERMINAL for r in terminal['targets'].values()):
        raise ValueError('All 90 B2 outcomes required before scoring')
    plan, refs, targets = full.prepared(output)
    root, bench = first30.execution_environment(output)
    from batch.testcase_metrics import compute, validate, summarize
    ref = refs['B2']
    assert first30.sha(Path(ref['manifest']).parent / 'ledger.jsonl') == terminal['ledgers']['B2']
    document = compute(bench, ref['prepared_id'])
    validate(document, bench)
    full.verify_set_counts(document)
    full.write(output / 'host-comparison/metrics-B2.json', document)
    rows = document['rows']
    positive = [r['testcase'] for r in rows if r['testcase'] is not None]
    current = {'rows': rows, 'methods': {m: summarize([r for r in rows if r['method'] == m], 'testcase') for m in full.METHODS},
               'all_task_counts': full.all_task_counts(rows),
               'macro': {k: sum(r[k] for r in positive) / len(positive) for k in ('precision', 'recall', 'f1')}}
    historical = plan['historical_results']
    assert first30.sha(Path(historical['path'])) == historical['sha256']
    controls = full.read(historical['path'])['groups']
    differences, sensitivity = {}, {}
    for name, control in controls.items():
        prior = {(r['task_id'], r['method']): r for r in control['rows']}
        assert all(prior[(r['task_id'], r['method'])]['labels_sha256'] == r['labels_sha256'] and
                   prior[(r['task_id'], r['method'])]['index_sha256'] == r['index_sha256'] for r in rows)
        differences[name] = {k: current['macro'][k] - control['macro'][k] for k in current['macro']}
    excluded = {r['task_id'] for r in plan['targets'] if r['pr'] == 8017}
    for name, group in {**controls, 'B2': current}.items():
        selected = [r for r in group['rows'] if r['task_id'] not in excluded]
        positives = [r['testcase'] for r in selected if r['testcase'] is not None]
        sensitivity[name] = {'all_task_counts': full.all_task_counts(selected),
                             'macro': {k: sum(r[k] for r in positives) / len(positives) for k in current['macro']}}
    report = {'at': full.now(), 'B2': current, 'historical_controls': {k: {'macro': v['macro'], 'all_task_counts': v['all_task_counts']} for k, v in controls.items()},
              'B2_minus_historical': differences, 'secondary_all_exclude_PR8017': sensitivity,
              'paired_inputs_check': 'PASS', 'comparison_limit': 'sequential historical controls; not simultaneous randomized groups'}
    full.write(output / 'host-comparison/results-B2.json', report)
    audits = [dict(full.log_audit(root, t), group='B2') for _, t in targets.values()]
    full.write(output / 'runtime-audit.json', {'rows': audits, 'at': full.now()})
    full.write(output / 'token-usage-summary.json', {'B2': full.usage_summary(audits)})
    full.write(output / 'completion.json', {'status': 'COMPLETE', 'targets': 90, 'groups': ['B2'], 'at': full.now(),
               'results_sha256': first30.sha(output / 'host-comparison/results-B2.json')})
    progress(output, 'COMPLETE', **full.status(output))


def register_ui(output):
    full.check(output)
    path = Path('/home/wangzuohit/NLPU/sdd-bench/scrapy-sdd/batch/viewer/rounds.json')
    registry = full.read(path)
    identifier = 'scrapy-ti-b2-first30-20261120-v1'
    entry = {'id': identifier, 'name': 'B2组 · B流程 · 拟合权重（Scrapy留出）',
             'provider': 'test-intention-run-v1', 'run_root': str(output.resolve()),
             'plan_sha256': first30.sha(output / 'plan.json'),
             'groups': [{'batch_id': identifier, 'name': 'B2 · 30 PR · 三SDD'}]}
    registry['rounds'] = [entry] + [r for r in registry['rounds'] if r['id'] != identifier]
    full.write(path, registry)
    print(__import__('json').dumps({'registered': identifier}), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['setup', 'prepare', 'acceptance', 'run', 'compare', 'register-ui', 'status'])
    p.add_argument('--output', type=Path, default=OUTPUT)
    args = p.parse_args()
    configure(args.output)
    if args.action == 'status':
        print(__import__('json').dumps(full.status(args.output)))
    else:
        globals()[args.action.replace('-', '_')](args.output)


if __name__ == '__main__':
    main()
