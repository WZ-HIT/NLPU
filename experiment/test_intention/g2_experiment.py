"""G preparation, explicit dispatch gate, terminal reporting and host evaluation.

prepare-all NEVER dispatches models. run requires a separate, plan-bound user
authorization record and executes only from the frozen execution root.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys
import tomllib

from . import first30, matched_completion as full, matched_pilot, g_search
from .static_ti_bundle import read_bytes, sha, validate as validate_bundle

BASE = Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PREVIOUS = BASE/'static-ti-ef2-experiment-20261118-v1'
PUBLICATION = BASE/'g2-materials-20261120-v1'
OUTPUT = BASE/'g2-experiment-20261120-v1'
PROJECT = Path(__file__).resolve().parents[2]
GROUP = 'G2'
CONFIG = 'g2-first30-20261120-v1.json'
ROUND = 'g2-first30-20261120-001'


def configure(output):
    full.OUTPUT = output
    full.GROUPS = (GROUP,)
    full.TOTAL = full.NEW = 90
    full.REUSED = 0


def progress(output, stage, **extra):
    value = {'at': full.now(), 'group': GROUP, 'stage': stage, **extra}
    full.write(output/'execution-status.json', value)
    print(json.dumps(value, ensure_ascii=False), flush=True)


def setup(output):
    if output.exists():
        raise ValueError('Use a fresh G experiment directory')
    release = json.loads(read_bytes(PUBLICATION/'acceptance.json'))
    if release['status'] != 'PASS' or release['base_count'] != 22:
        raise ValueError('Latest G materials are not accepted')
    oldplan = json.loads(read_bytes(PREVIOUS/'plan.json'))
    targets = [dict(row, group='G2', pilot=False) for row in oldplan['targets'] if row['group']=='E2']
    if len(targets)!=90 or len({(r['task_id'],r['method']) for r in targets})!=90:
        raise ValueError('Expected the original 30 PR x three SDD identities')
    output.mkdir(parents=True)
    progress(output, 'COPYING_G_RUNTIME_NO_MODELS')
    oldroot = PREVIOUS/'execution-root'
    root = output/'execution-root'
    def ignore(directory, names):
        relative = Path(directory).relative_to(oldroot).as_posix()
        excluded = {'__pycache__', '.pytest_cache'} & set(names)
        if relative=='sdd-bench/scrapy-sdd/batch':
            excluded |= {'runs'} & set(names)
        if relative=='experiment-artifacts':
            excluded |= set(names)
        return excluded
    shutil.copytree(oldroot, root, ignore=ignore)
    bench = root/first30.BENCH_REL
    overlays = [first30.BENCH_REL/'batch'/name for name in
                ('stages.py','test_intention.py','g_iteration.py','intention_results.py')]
    overlays += [p.relative_to(PROJECT) for p in (PROJECT/first30.BENCH_REL/'batch/public_detect').glob('*') if p.is_file()]
    overlays += [Path('experiment/test_intention')/name for name in
                 ('g2_experiment.py','g2_runtime_probe.py','g_bundle.py','g2_reader.py','g_search.py',
                  'g_step2_acceptance.py','static_call_graph.py','static_ti_bundle.py',
                  'static_ti_reader.py','G_EXPERIMENT_PLAN.md','G_STEP2.md','G_STEP3.md',
                  'G_WEIGHT_CALIBRATION.md')]
    overlays += [Path('experiment/test_intention')/name for name in ('g2_workflow.py','G2_EXPERIMENT_PLAN.md')]
    for relative in overlays:
        path = root/relative
        path.parent.mkdir(parents=True, exist_ok=True)
        origin = PROJECT/relative
        if relative == first30.BENCH_REL/'batch/g_iteration.py':
            origin = PROJECT/first30.BENCH_REL/'batch/g2_iteration.py'
        shutil.copyfile(origin, path)
    probe = Path('experiment/test_intention/matched_runtime_probe.py')
    shutil.copyfile(PROJECT/'experiment/test_intention/g2_runtime_probe.py',root/probe)
    overlays.append(probe)
    files = {}
    allowed = {str(p) for p in overlays}
    for relative, checksum in json.loads(read_bytes(PREVIOUS/'execution-lock.json'))['files'].items():
        if '/batch/runs/' in relative:
            continue
        actual = sha(root/relative)
        if relative not in allowed and actual!=checksum:
            raise ValueError('Unexpected frozen runtime drift: '+relative)
        files[relative] = actual
    for relative in allowed:
        files[relative] = sha(root/relative)
    artifacts = {}
    for base in sorted({r['base_sha'] for r in targets}):
        source = PUBLICATION/'materials'/base
        pinned = release['artifacts'][base]['sha256']
        manifest = validate_bundle(source)
        if sha(source/'manifest.json')!=pinned or manifest['material_group']!='G2':
            raise ValueError('G publication changed')
        # Both code and guide must match this revision, not an earlier valid release.
        if manifest.get('search_default') != 20:
            raise ValueError('G2 requires search default 20')
        if manifest['files']['read.py']!=sha(PROJECT/'experiment/test_intention/g2_reader.py'):
            raise ValueError('G publication reader is stale')
        if (manifest['search_contract'].get('ranking_version')!=g_search.VERSION or
                manifest['search_contract']['weights']!=g_search.WEIGHTS or
                manifest['files'].get('g_search.py')!=sha(PROJECT/'experiment/test_intention/g_search.py')):
            raise ValueError('G publication calibration is stale')
        destination = root/'experiment-artifacts/g'/base
        shutil.copytree(source, destination)
        artifacts[base] = {'path':(destination/'manifest.json').relative_to(root).as_posix(),'sha256':pinned}
        files[artifacts[base]['path']] = pinned
        progress(output, 'COPYING_G_MATERIALS_NO_MODELS', bases=len(artifacts), total_bases=22)
    config = json.loads(read_bytes(root/oldplan['configs']['E2']))
    config.update(experiment_id='g2-first30-20261120-v1',
                  test_intention={'entrypoint':'test-intentions/README.md','artifacts':artifacts})
    config.pop('dynamic_trace',None)
    config_path = bench/'batch/experiments'/CONFIG
    full.write(config_path,config)
    files[config_path.relative_to(root).as_posix()] = sha(config_path)
    runtime = bench/'environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates'
    common = tomllib.loads((runtime/'config.toml').read_text())
    profile = tomllib.loads((runtime/'deepseek-flash.config.toml').read_text())
    if (not common['features']['rollout_budget']['enabled'] or
            common['features']['rollout_budget']['limit_tokens']!=100000 or
            profile['model']!='deepseek-flash' or profile['model_reasoning_effort']!='high'):
        raise ValueError('Unexpected runtime/model/budget')
    sys.path.insert(0,str(bench))
    from batch import g_iteration, stages
    prompts = {}
    for method in full.METHODS:
        info = stages.METHODS[method]
        path = root/'experiment-artifacts/g-prompts'/f'{method}.txt'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(g_iteration.prompt(method,info['planning_mount_path'],', '.join(info['detect_phases'])))
        relative = path.relative_to(root).as_posix()
        files[relative] = sha(path)
        prompts[method] = {'path':relative,'sha256':sha(path)}
    plan = {'version':'g2-run-v1','created_at':full.now(),'groups':['G2'],
            'prs':oldplan['prs'],'targets':targets,'configs':{'G2':config_path.relative_to(root).as_posix()},
            'new_target_count':90,'total_target_count':90,'reused_target_count':0,
            'model':'deepseek-flash','effort':'high','rollout_per_target':100000,
            'timeout_seconds':2700,'formal_attempts':1,'max_parallel':3,
            'budget_policy':'existing_balance_no_topup','topup_allowed':False,
            'scope_source':str(PREVIOUS/'plan.json'),'scope_source_sha256':sha(PREVIOUS/'plan.json'),
            'publication_source':str(PUBLICATION),'publication_acceptance_sha256':sha(PUBLICATION/'acceptance.json'),
            'prompts':prompts,'native_reminder_remaining_tokens':[10000],
            'search_ranking_version':'g-four-repo-pr-macro-weights-v1',
            'search_default':20,
            'comparison_parent':str(BASE/'g-experiment-20261119-v3'),
            'intended_change':'Search default page size 100 -> 20; explicit limit and pagination retained',
            'agent_inputs':'PR task and base-derived TI/shared/static trees only; no context, gold, prior predictions or target diff',
            'evaluation':'Report actual delivery and old failure rule on the same runs; E2/F2 are historical controls'}
    full.write(output/'plan.json',plan)
    full.write(output/'reused-rows.json',{'source':str(PREVIOUS/'plan.json'),
               'source_sha256':sha(PREVIOUS/'plan.json'),'groups':{'G2':[]}})
    full.write(output/'authorization.json',{'status':'PREPARATION_ONLY',
               'scope':'Publish materials, freeze runtime, prepare 90 targets, run 66 no-model probes and register progress UI',
               'formal_execution_authorized':False,'groups':['G2'],'target_limit':90,
               'budget_policy':'existing_balance_no_topup','retries_allowed':False,'topup_allowed':False,
               'plan_sha256':sha(output/'plan.json')})
    full.write(output/'execution-lock.json',{'files':files,'plan_sha256':sha(output/'plan.json'),
               'pilot_reuse_sha256':sha(output/'reused-rows.json')})
    progress(output,'SETUP_COMPLETE_NO_MODELS',targets=90)


def prepare(output):
    plan = full.check(output)
    root,bench = first30.execution_environment(output)
    from batch.rounds import prepare_round
    progress(output,'PREPARING_NO_MODELS')
    value = prepare_round(root/plan['configs']['G2'],ROUND,root=root)
    if value['target_count']!=90:
        raise ValueError('Expected 90 prepared G targets')
    path = bench/'batch/runs'/value['prepared_id']/'prepared-round.json'
    full.write(output/'prepared-groups.json',{'G2':{'prepared_id':value['prepared_id'],
               'manifest':str(path),'sha256':sha(path)}})
    lock = full.read(output/'execution-lock.json')
    lock['files'][path.relative_to(root).as_posix()] = sha(path)
    for task in (path.parent/'tasks').iterdir():
        for item in task.rglob('*'):
            parts = item.relative_to(task).parts
            if item.is_file() and parts[0] not in ('runs','runtime-inputs') and '__pycache__' not in parts:
                lock['files'][item.relative_to(root).as_posix()] = sha(item)
    full.write(output/'execution-lock.json',lock)
    progress(output,'PREPARED_NO_MODELS',targets=90,prepared_id=value['prepared_id'])


def acceptance(output):
    plan,refs,targets = full.prepared(output)
    root,bench = first30.execution_environment(output)
    from .matched_completion_acceptance import probe,workspace_files
    from batch import g_iteration,stages
    oldrefs = json.loads(read_bytes(PREVIOUS/'prepared-groups.json'))
    oldref = oldrefs['E2']
    if sha(Path(oldref['manifest']))!=oldref['sha256']:
        raise ValueError('Historical prepared reference changed')
    old = {(t['task_id'],t['method']):(PREVIOUS/'execution-root'/t['task_manifest']['path']).parent
           for t in json.loads(read_bytes(Path(oldref['manifest'])))['targets']}
    records,selected = [],{}
    for row in plan['targets']:
        method,base = row['method'],row['base_sha']
        _,target = targets[('G2',row['task_id'],method)]
        task = target['task_manifest'].parent
        workspace = task/'runs'/method/'detect/workspace'
        material = validate_bundle(workspace/'test-intentions')
        original = old[(row['task_id'],method)]
        if sha(task/'experiment-inputs/task.md')!=sha(original/'experiment-inputs/task.md'):
            raise ValueError('Public task differs from E2/F2')
        if workspace_files(workspace)!=workspace_files(original/'runs'/method/'detect/workspace'):
            raise ValueError('Base source or SDD initialization differs')
        if (material['representation_format']!='g-menu-iteration-v1' or
                sha(workspace/'test-intentions/manifest.json')!=
                sha(root/'experiment-artifacts/g'/base/'manifest.json') or
                (workspace/'test-traces').exists()):
            raise ValueError('Wrong G material or input boundary')
        for relative,checksum in material['source_files'].items():
            if sha(workspace/relative)!=checksum:
                raise ValueError('Base source changed')
        records.append({'task_id':row['task_id'],'method':method,'base_sha':base,'status':'PASS'})
        selected.setdefault((base,method),(row,target))
    for method,reference in plan['prompts'].items():
        info = stages.METHODS[method]
        if (root/reference['path']).read_text()!=g_iteration.prompt(method,info['planning_mount_path'],', '.join(info['detect_phases'])):
            raise ValueError('Frozen complete prompt differs from actual stage prompt')
    full.write(output/'prepared-input-verification.json',{'status':'PASS','count':90,'targets':records,
               'same_task_source_and_sdd_as_E2F2':True,'labels_read':False})
    progress(output,'CONTAINER_PROBES_NO_MODELS',combinations=len(selected))
    if len(selected)!=66:
        raise ValueError('Expected 66 base x SDD combinations')
    with ThreadPoolExecutor(max_workers=3) as pool:
        probes = list(pool.map(lambda pair:probe(output,*pair),selected.values()))
    if any(p['returncode'] or not p['probe'].get('pass') for p in probes):
        raise ValueError('G container preflight failed; model dispatch remains closed')
    # Probes use temporary planning subdirectories and must leave original inputs intact.
    for _,target in targets.values():
        workspace = target['task_manifest'].parent/'runs'/target['method']/'detect/workspace'
        from batch.stages import _verify_initial_detect_workspace
        _verify_initial_detect_workspace(target['task_manifest'].parent,target['method'],workspace)
    full.check(output)
    full.write(output/'offline-acceptance.json',{'status':'PASS','targets':90,'container_combinations':66,
               'execution_lock_sha256':sha(output/'execution-lock.json'),'provider_requests':0,
               'credential_mounted_in_probes':False,'prepared_input_verification_sha256':sha(output/'prepared-input-verification.json')})
    progress(output,'G2_READY_AWAITING_MODEL_AUTHORIZATION',targets=90,container_combinations=66,formal_starts=0)


def require_dispatch_authorization(output):
    auth = full.read(output/'authorization.json')
    if (auth.get('formal_execution_authorized') is not True or auth.get('status')!='AUTHORIZED_BY_USER' or
            auth.get('plan_sha256')!=sha(output/'plan.json') or auth.get('groups')!=['G2'] or
            auth.get('target_limit')!=90 or auth.get('retries_allowed') is not False or
            auth.get('topup_allowed') is not False):
        raise ValueError('G model execution is not authorized; preparation does not authorize dispatch')


def run(output):
    require_dispatch_authorization(output)
    if PROJECT.resolve()!=(output/'execution-root').resolve():
        raise ValueError('Run G from its frozen execution-root')
    progress(output,'RUNNING_AUTHORIZED_G2_ONLY')
    full.run(output)
    progress(output,'ALL_TERMINAL_SCORING_ON_HOST')
    compare(output)


def old_rule_rows(rows,recovered,gold_by_task):
    """Same observed run, with recovered deliveries scored as old-rule failures."""
    from batch.testcase_metrics import score
    result = deepcopy(rows)
    for row in result:
        if (row['task_id'],row['method']) not in recovered:
            continue
        gold = gold_by_task[row['task_id']]
        row.update(state='FAILED',prediction={**row['prediction'],'testcases':[],'invalid':[],'files':[]})
        row['false_alarm_count'] = 0
        if gold:
            row['status'] = 'FAILED_ZERO'
            row['testcase'] = score([],gold)
            row['scoped_file'] = score([],sorted({i.split('::')[0] for i in gold}))
        else:
            row['status'] = 'NO_POSITIVE_GOLD'
            row['testcase'] = row['scoped_file'] = None
    return result


def compare(output):
    terminal = full.read(output/'terminal.json')
    if len(terminal['targets'])!=90 or any(r['state'] not in matched_pilot.TERMINAL for r in terminal['targets'].values()):
        raise ValueError('All 90 terminal outcomes required before host labels')
    plan,refs,targets = full.prepared(output)
    root,bench = first30.execution_environment(output)
    from batch.testcase_metrics import compute,validate,summarize
    if sha(Path(refs['G2']['manifest']).parent/'ledger.jsonl')!=terminal['ledgers']['G2']:
        raise ValueError('Terminal ledger changed')
    document = compute(bench,refs['G2']['prepared_id'])
    validate(document,bench)
    full.verify_set_counts(document)
    deliveries,recovered,audits = [],set(),[]
    for (_,task,method),(_,target) in targets.items():
        execution = target['task_manifest'].parent/'runs'/method/'detect/executions'/target['run_id']/'attempt-1'
        path = execution/'g-delivery.json'
        value = full.read(path) if path.exists() else {'status':'FAILED'}
        if value['status']=='ROLLOUT_RECOVERED':
            recovered.add((task,method))
        deliveries.append({'task_id':task,'method':method,**value})
        audits.append(dict(full.log_audit(root,target),group='G2'))
    legacy = old_rule_rows(document['rows'],recovered,{k:v['labels']['testcases'] for k,v in document['tasks'].items()})
    def metrics(rows):
        methods = {m:summarize([r for r in rows if r['method']==m],'testcase') for m in full.METHODS}
        return {'rows':rows,'methods':methods,'all_task_counts':full.all_task_counts(rows),
                'macro':{k:sum(v[k+'_macro'] for v in methods.values())/3 for k in ('precision','recall','f1')}}
    result = {'group':'G2','targets':90,'at':full.now(),'actual_delivery':metrics(document['rows']),
              'old_failure_rule':metrics(legacy),'deliveries':deliveries,
              'delivery_counts':dict(Counter(r['status'] for r in deliveries)),
              'comparison_limit':'G is historical. G2 changes only the default search page size (100 to 20) and matching guide/prompt text; explicit limits remain available. Model variation and run timing remain confounders.'}
    full.write(output/'host-comparison/metrics-G2.json',document)
    full.write(output/'host-comparison/results-G2.json',result)
    full.write(output/'runtime-audit.json',{'rows':audits,'at':full.now()})
    full.write(output/'token-usage-summary.json',full.usage_summary(audits))
    full.write(output/'completion.json',{'status':'COMPLETE','targets':90,'groups':['G2'],'at':full.now(),
               'results_sha256':sha(output/'host-comparison/results-G2.json')})
    progress(output,'COMPLETE',**full.status(output))


def prepare_all(output):
    if not output.exists():
        setup(output)
    with (output/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        stat = Path(f'/proc/{os.getpid()}/stat').read_text().split(') ',1)[1].split()
        full.write(output/'workflow-process.json',{'pid':os.getpid(),'start_ticks':stat[19],'mode':'PREPARATION_ONLY'})
        try:
            if not (output/'prepared-groups.json').exists():
                prepare(output)
            if not (output/'offline-acceptance.json').exists():
                acceptance(output)
        except BaseException as error:
            progress(output,'STOPPED_INSPECT_REQUIRED',error=str(error))
            raise


def register_ui(output):
    plan = full.check(output)
    path = PROJECT/first30.BENCH_REL/'batch/viewer/rounds.json'
    registry = full.read(path)
    identifier = 'scrapy-ti-g2-first30-20261120-v1'
    entry = {'id':identifier,'name':'G2组 · Search默认20 · 30 PR',
             'provider':'test-intention-run-v1','run_root':str(output.resolve()),
             'plan_sha256':sha(output/'plan.json'),'experiment_group':'G2',
             'groups':[{'batch_id':identifier,'name':'G2组 · 首批30 PR · 三SDD'}]}
    registry['rounds'] = [entry]+[r for r in registry['rounds'] if r['id']!=identifier]
    full.write(path,registry)
    print(json.dumps({'registered':identifier,'url':'/round/'+identifier}),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('setup','prepare','acceptance','prepare-all','register-ui','run','compare','status'))
    parser.add_argument('--output',type=Path,default=OUTPUT)
    args = parser.parse_args()
    configure(args.output)
    if args.action=='status':
        print(json.dumps(full.status(args.output)))
    else:
        {'setup':setup,'prepare':prepare,'acceptance':acceptance,'prepare-all':prepare_all,
         'register-ui':register_ui,'run':run,'compare':compare}[args.action](args.output)


if __name__=='__main__':
    main()
