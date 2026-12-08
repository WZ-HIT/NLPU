"""Authorized D2 rerun: frozen repaired v2 material, 30 PR x three SDDs.

Material family stays D (the v2 reader contract); experiment/journal group is D2.
No trace/semantic regeneration, historical prediction reuse or automatic retry.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
from pathlib import Path
import shutil
import sys
import tomllib

from . import first30, matched_completion as full, matched_pilot
from .stage_b_bundle import checked

PREVIOUS = Path('/data2/wangzuohit/NLPU-experiments/test-intention/dynamic-d-experiment-20261114-v1')
PUBLICATION = PREVIOUS.parent/'investigation-v2-offline-20261116-v2'
OUTPUT = PREVIOUS.parent/'dynamic-d2-experiment-20261116-v1'
GROUP = 'D2'
TOTAL = 90
CONFIG = 'dynamic-d2-first30-20261116-v1.json'
ROUND = 'dynamic-d2-first30-20261116-001'


def configure(output):
    full.OUTPUT = output
    full.GROUPS = (GROUP,)
    full.TOTAL = full.NEW = TOTAL
    full.REUSED = 0


def progress(output, stage, **kwargs):
    value = {'at': full.now(), 'group': GROUP, 'stage': stage, **kwargs}
    full.write(output/'execution-status.json', value)
    print(json.dumps(value, ensure_ascii=False), flush=True)


def setup(output):
    if output.exists():
        raise ValueError('Use a new experiment directory; refusing overwrite')
    acceptance = full.read(PUBLICATION/'acceptance.json')
    seal = full.read(PUBLICATION/'verification-seal.json')
    if (acceptance['status'] != 'PASS' or acceptance['bases'] != 22 or
            any(first30.sha(PUBLICATION/p) != h for p, h in seal['files'].items())):
        raise ValueError('Repaired v2 publication is not accepted or changed')
    oldplan = full.read(PREVIOUS/'plan.json')
    schedule = [dict(r, group=GROUP, pilot=False) for r in oldplan['targets']]
    if len(schedule) != TOTAL or len({(r['task_id'], r['method']) for r in schedule}) != TOTAL:
        raise ValueError('Expected exactly the original 90 task/method identities')
    output.mkdir(parents=True)
    progress(output, 'COPYING_FROZEN_D_RUNTIME_NO_MODELS')
    oldroot = PREVIOUS/'execution-root'; root = output/'execution-root'
    def ignore(directory, names):
        relative = Path(directory).relative_to(oldroot).as_posix()
        skip = {'__pycache__', '.pytest_cache'} & set(names)
        if relative == 'sdd-bench/scrapy-sdd/batch':
            skip |= {'runs'} & set(names)
        if relative == 'experiment-artifacts':
            skip |= set(names)
        return skip
    shutil.copytree(oldroot, root, ignore=ignore)
    project = Path(__file__).resolve().parents[2]
    overlays = [first30.BENCH_REL/'batch/stages.py',
                first30.BENCH_REL/'batch/public_detect/contract.py',
                first30.BENCH_REL/'batch/public_detect/investigation.py']
    overlays += [Path('experiment/test_intention')/name for name in (
        'dynamic_d2_experiment.py', 'dynamic_d2_runtime_probe.py', 'dynamic_d2_status.py')]
    for relative in overlays:
        destination = root/relative; destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(project/relative, destination)
    shutil.copyfile(project/'experiment/test_intention/dynamic_d2_runtime_probe.py',
                    root/'experiment/test_intention/matched_runtime_probe.py')
    bench = root/first30.BENCH_REL
    config = full.read(bench/'batch/experiments/dynamic-d-first30-20261114-v1.json')
    published = {r['base_sha']: r for r in full.read(PUBLICATION/'materials.json') if r['group'] == 'D'}
    artifacts = {}; sources = {}
    for base in sorted({r['base_sha'] for r in schedule}):
        ref = published[base]; source_manifest = Path(ref['path'])
        if first30.sha(source_manifest) != ref['sha256']:
            raise ValueError('Published v2 manifest changed')
        material = checked(source_manifest.parent)
        if material['representation_format'] != 'dynamic-intention-v2' or material['material_group'] != 'D':
            raise ValueError('D2 requires the repaired dynamic v2 material')
        destination = root/'experiment-artifacts/dynamic/D2'/base
        shutil.copytree(source_manifest.parent, destination)
        artifacts[base] = {'path': (destination/'manifest.json').relative_to(root).as_posix(),
                           'sha256': first30.sha(destination/'manifest.json')}
        sources[str(source_manifest)] = ref['sha256']
        progress(output, 'COPYING_D2_MATERIAL_NO_MODELS', bases=len(artifacts), expected_bases=22)
    config.update(experiment_id='dynamic-d2-first30-20261116-v1',
                  test_intention={'entrypoint': 'test-intentions/README.md', 'artifacts': artifacts})
    config.pop('dynamic_trace', None)
    config_path = bench/'batch/experiments'/CONFIG; full.write(config_path, config)
    runtime = bench/'environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates'
    common = tomllib.loads((runtime/'config.toml').read_text())
    profile = tomllib.loads((runtime/'deepseek-flash.config.toml').read_text())
    if (common['features']['rollout_budget']['limit_tokens'] != 100000 or
            not common['features']['rollout_budget']['enabled'] or profile['model'] != 'deepseek-flash' or
            profile['model_reasoning_effort'] != 'high'):
        raise ValueError('Frozen D runtime/budgets changed')
    files = {}; allowed = {str(p) for p in overlays} | {'experiment/test_intention/matched_runtime_probe.py'}
    for relative, digest in full.read(PREVIOUS/'execution-lock.json')['files'].items():
        if '/batch/runs/' in relative:
            continue
        actual = first30.sha(root/relative)
        if relative not in allowed and actual != digest:
            raise ValueError('Unexpected runtime/source drift: '+relative)
        files[relative] = actual
    for relative in allowed:
        files[relative] = first30.sha(root/relative)
    files[config_path.relative_to(root).as_posix()] = first30.sha(config_path)
    plan = {'version': 'dynamic-d2-run-v1', 'created_at': full.now(), 'groups': [GROUP],
        'material_family': 'D', 'material_version': 'dynamic-intention-v2',
        'prs': config['prs'], 'targets': schedule, 'configs': {GROUP: config_path.relative_to(root).as_posix()},
        'new_target_count': TOTAL, 'total_target_count': TOTAL, 'reused_target_count': 0,
        **{k: oldplan[k] for k in ('model', 'effort', 'rollout_per_target', 'timeout_seconds',
                                   'formal_attempts', 'max_parallel', 'budget_policy', 'topup_allowed')},
        'historical_D_reference': str(PREVIOUS/'host-comparison/results-D.json'),
        'historical_C_reference': oldplan['historical_C_reference'],
        'comparison_limit': 'D2 only is rerun. D and C are historical, not contemporaneous controls. '
                            'Presentation, auditing and static-maintenance investigation changed together. '
                            'The 30 PRs informed development, not a fresh holdout.',
        'scope_source': str(PREVIOUS/'plan.json'), 'scope_source_sha256': first30.sha(PREVIOUS/'plan.json'),
        'publication_source_files': sources,
        'publication_acceptance_sha256': first30.sha(PUBLICATION/'acceptance.json'),
        'agent_inputs': 'Public task and base-derived v2 D bundle only; no replay, historical predictions, '
                        'missed-neighbor lists, context, gold or target implementation diff.'}
    full.write(output/'plan.json', plan)
    full.write(output/'reused-rows.json', {'source': str(PREVIOUS/'plan.json'),
        'source_sha256': first30.sha(PREVIOUS/'plan.json'), 'groups': {GROUP: []}})
    full.write(output/'authorization.json', {'status': 'AUTHORIZED_BY_USER',
        'user_request': '请按照新版动态关系修复后的版本重新执行D，命名为D2组',
        'groups': [GROUP], 'target_limit': TOTAL, 'budget_policy': 'existing_balance_no_topup',
        'retries_allowed': False, 'topup_allowed': False, 'new_generation_requests': 0,
        'inherited_budget_policy_source': str(PREVIOUS/'authorization.json'),
        'plan_sha256': first30.sha(output/'plan.json')})
    full.write(output/'execution-lock.json', {'files': files, 'plan_sha256': first30.sha(output/'plan.json'),
        'pilot_reuse_sha256': first30.sha(output/'reused-rows.json')})
    progress(output, 'SETUP_COMPLETE_NO_MODELS', targets=TOTAL)


def prepare(output):
    plan = full.check(output); root, bench = first30.execution_environment(output)
    from batch.rounds import prepare_round
    manifest = prepare_round(root/plan['configs'][GROUP], ROUND, root=root)
    if manifest['target_count'] != TOTAL:
        raise ValueError('Expected exactly 90 D2 targets')
    path = bench/'batch/runs'/manifest['prepared_id']/'prepared-round.json'
    full.write(output/'prepared-groups.json', {GROUP: {'prepared_id': manifest['prepared_id'],
        'manifest': str(path), 'sha256': first30.sha(path)}})
    lock = full.read(output/'execution-lock.json')
    lock['files'][path.relative_to(root).as_posix()] = first30.sha(path)
    full.write(output/'execution-lock.json', lock)
    progress(output, 'PREPARED_NO_MODELS', targets=TOTAL, prepared_id=manifest['prepared_id'])


def acceptance(output):
    plan, refs, targets = full.prepared(output); root, bench = first30.execution_environment(output)
    from .matched_completion_acceptance import workspace_files, probe
    from batch.stages import detect_prompt, matched_material_prompt
    oldref = full.read(PREVIOUS/'prepared-groups.json')['D']
    if first30.sha(Path(oldref['manifest'])) != oldref['sha256']:
        raise ValueError('Historical D prepared reference changed')
    old = {}
    for t in full.read(Path(oldref['manifest']))['targets']:
        old[(t['task_id'], t['method'])] = (PREVIOUS/'execution-root'/t['task_manifest']['path']).parent
    rows = []; selected = {}
    for row in plan['targets']:
        _, target = targets[(GROUP, row['task_id'], row['method'])]
        task = target['task_manifest'].parent; workspace = task/'runs'/row['method']/'detect/workspace'
        material = checked(workspace/'test-intentions')
        if (material['material_group'] != 'D' or material['representation_format'] != 'dynamic-intention-v2'
                or (workspace/'test-traces').exists()):
            raise ValueError('Wrong D2 input')
        original = old[(row['task_id'], row['method'])]
        if first30.sha(task/'experiment-inputs/task.md') != first30.sha(original/'experiment-inputs/task.md'):
            raise ValueError('Task changed from original D')
        if workspace_files(workspace) != workspace_files(original/'runs'/row['method']/'detect/workspace'):
            raise ValueError('Initial base/SDD differs from original D')
        for relative, digest in material['source_files'].items():
            if first30.sha(workspace/relative) != digest:
                raise ValueError('Base source changed')
        expected = plan['publication_source_files'][str(PUBLICATION/'materials/D'/row['base_sha']/'manifest.json')]
        if first30.sha(workspace/'test-intentions/manifest.json') != expected:
            raise ValueError('D2 material mount differs')
        rows.append({'task_id': row['task_id'], 'method': row['method'], 'base_sha': row['base_sha'],
                     'material_sha256': expected, 'status': 'PASS'})
        selected.setdefault((row['base_sha'], row['method']), (row, target))
    full.write(output/'prepared-input-verification.json', {'status': 'PASS', 'targets': rows,
        'count': len(rows), 'historical_D_source_and_task_match': True, 'comparison_is_historical': True})
    progress(output, 'CONTAINER_PROBES_NO_MODELS', combinations=len(selected))
    with ThreadPoolExecutor(max_workers=3) as pool:
        probes = list(pool.map(lambda pair: probe(output, *pair), selected.values()))
    if any(p['returncode'] or not p['probe'].get('pass') for p in probes):
        raise ValueError('D2 container probe failed; no models may start')
    for method in full.METHODS:
        (output/('prompt-'+method+'.txt')).write_text(detect_prompt(method, 'testcase-v1')+matched_material_prompt('D', 2))
    key = Path.home()/'.config/sdd-bench/deepseek-api-key'
    if not key.is_file() or key.is_symlink() or not key.stat().st_size:
        raise ValueError('Credential file unavailable')
    full.write(output/'offline-acceptance.json', {'status': 'PASS', 'targets': TOTAL,
        'container_combinations': len(probes), 'execution_lock_sha256': first30.sha(output/'execution-lock.json'),
        'provider_requests': 0, 'credential_mounted_in_probes': False,
        'prepared_input_verification_sha256': first30.sha(output/'prepared-input-verification.json')})
    progress(output, 'ACCEPTED_READY_FOR_AUTHORIZED_D2_RUN', targets=TOTAL)


def compare(output):
    terminal = full.read(output/'terminal.json')
    if len(terminal['targets']) != TOTAL or any(r['state'] not in matched_pilot.TERMINAL for r in terminal['targets'].values()):
        raise ValueError('All 90 terminal outcomes required before host labels')
    plan, refs, targets = full.prepared(output); root, bench = first30.execution_environment(output)
    from batch.testcase_metrics import compute, validate, summarize
    ref = refs[GROUP]
    if first30.sha(Path(ref['manifest']).parent/'ledger.jsonl') != terminal['ledgers'][GROUP]:
        raise ValueError('Ledger changed after terminal barrier')
    document = compute(bench, ref['prepared_id']); validate(document, bench); full.verify_set_counts(document)
    rows = document['rows']; counts = full.all_task_counts(rows)
    result = {'group': GROUP, 'targets': TOTAL, 'at': full.now(), 'all_task_counts': counts,
        'methods': {m: summarize([r for r in rows if r['method'] == m], 'testcase') for m in full.METHODS},
        'rows': rows, **{k: plan[k] for k in ('historical_C_reference', 'historical_D_reference', 'comparison_limit')}}
    result['macro'] = {k: sum(result['methods'][m][k+'_macro'] for m in full.METHODS)/3
                       for k in ('precision', 'recall', 'f1')}
    full.write(output/'host-comparison/metrics-D2.json', document)
    full.write(output/'host-comparison/results-D2.json', result)
    audits = [dict(full.log_audit(root, target), group=GROUP) for _, target in targets.values()]
    full.write(output/'runtime-audit.json', {'rows': audits, 'at': full.now()})
    full.write(output/'token-usage-summary.json', full.usage_summary(audits))
    macro = result['macro']
    (output/'RESULTS.md').write_text('# D2 组实验结果\n\n30 PR × 3 SDD，90 项；失败保留，无正例任务单列。C/D 均为历史对照。\n\n'+
        f"Macro P/R/F1：{macro['precision']:.2%} / {macro['recall']:.2%} / {macro['f1']:.2%}。\n\n"+
        f"全部计数：{json.dumps(counts, ensure_ascii=False)}\n")
    full.write(output/'completion.json', {'status': 'COMPLETE', 'group': GROUP, 'targets': TOTAL,
        'at': full.now(), 'states': full.status(output),
        'results_sha256': first30.sha(output/'host-comparison/results-D2.json')})
    progress(output, 'COMPLETE', **full.status(output))


def workflow(output):
    with (output/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if not (output/'prepared-groups.json').exists():
                progress(output, 'PREPARING_NO_MODELS'); prepare(output)
            if not (output/'offline-acceptance.json').exists():
                acceptance(output)
            progress(output, 'RUNNING_AUTHORIZED_D2_ONLY', **full.status(output))
            full.run(output)
            progress(output, 'ALL_TERMINAL_SCORING_ON_HOST', **full.status(output)); compare(output)
        except BaseException as exc:
            progress(output, 'STOPPED_INSPECT_REQUIRED', error_type=type(exc).__name__, error=str(exc),
                     automatic_model_retries=0, **full.status(output))
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['setup', 'prepare', 'acceptance', 'run', 'compare', 'workflow', 'status'])
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args(); output = args.output.resolve(); configure(output)
    {'setup': setup, 'prepare': prepare, 'acceptance': acceptance, 'run': full.run,
     'compare': compare, 'workflow': workflow, 'status': lambda o: print(json.dumps(full.status(o)))}[args.action](output)


if __name__ == '__main__':
    main()
