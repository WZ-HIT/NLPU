"""Authorized contemporaneous E/F experiment, with passive E page-2 measurements."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import tomllib

from . import first30, matched_completion as full, matched_pilot
from . import static_ti_bundle as bundle, static_ti_usage as usage

PREVIOUS = Path('/data2/wangzuohit/NLPU-experiments/test-intention/dynamic-d2-experiment-20261116-v1')
OUTPUT = PREVIOUS.parent/'static-ti-ef-experiment-20261117-v1'
GROUPS = {'E':'paged','F':'full'}
TOTAL = 180
GENERATION = 1
RUN_DATE = '20261117'
MATERIAL_ROOT = None


def configure(output, generation=1):
    global PREVIOUS, GROUPS, GENERATION, RUN_DATE, MATERIAL_ROOT
    GENERATION = generation
    parent = OUTPUT.parent
    if generation == 2:
        PREVIOUS = parent/'static-ti-ef-experiment-20261117-v1'
        GROUPS = {'E2':'paged','F2':'full'}
        RUN_DATE = '20261118'
        MATERIAL_ROOT = parent/'static-ti-bm25-20261118-v1'
    else:
        PREVIOUS = parent/'dynamic-d2-experiment-20261116-v1'
        GROUPS = {'E':'paged','F':'full'}
        RUN_DATE = '20261117'
        MATERIAL_ROOT = None
    full.OUTPUT=output;full.GROUPS=tuple(GROUPS);full.TOTAL=full.NEW=TOTAL;full.REUSED=0


def progress(output,stage,**extra):
    value={'at':full.now(),'groups':list(GROUPS),'stage':stage,**extra}
    full.write(output/'execution-status.json',value);print(json.dumps(value),flush=True)


def schedule(old):
    source=old['targets']
    if len(source)!=90 or len({(r['task_id'],r['method']) for r in source})!=90:
        raise ValueError('Expected the existing 30 PR x 3 SDD scope')
    rows=[]
    left, right = GROUPS
    for number,row in enumerate(source):
        order=(left,right) if number%2==0 else (right,left)
        rows += [dict(row,group=group,pilot=False) for group in order]
    return rows


def setup(output):
    if output.exists():raise ValueError('Use a fresh experiment root')
    oldplan=json.loads(bundle.read_bytes(PREVIOUS/'plan.json'))
    scope = oldplan
    if GENERATION == 2:
        if oldplan['groups'] != ['E','F']:
            raise ValueError('Expected frozen E/F source scope')
        scope = dict(oldplan, targets=[r for r in oldplan['targets'] if r['group']=='E'])
        release = json.loads(bundle.read_bytes(MATERIAL_ROOT/'acceptance.json'))
        if release['status'] != 'PASS' or release['search_version'] != bundle.reader.SEARCH_VERSION:
            raise ValueError('Published BM25 material is not accepted')
    rows=schedule(scope)
    output.mkdir(parents=True);progress(output,'COPYING_FROZEN_RUNTIME_NO_MODELS')
    oldroot=PREVIOUS/'execution-root';root=output/'execution-root'
    def ignore(directory,names):
        relative=Path(directory).relative_to(oldroot).as_posix()
        excluded={'__pycache__','.pytest_cache'} & set(names)
        if relative=='sdd-bench/scrapy-sdd/batch':excluded |= {'runs'} & set(names)
        if relative=='experiment-artifacts':excluded |= set(names)
        return excluded
    shutil.copytree(oldroot,root,ignore=ignore)
    project=Path(__file__).resolve().parents[2]
    overlays=[first30.BENCH_REL/'batch/stages.py',first30.BENCH_REL/'batch/test_intention.py']
    overlays += [Path('experiment/test_intention')/name for name in (
        'static_ti.py','static_ti_bundle.py','static_ti_reader.py','static_ti_usage.py',
        'static_ti_verify.py','static_ti_experiment.py','static_ti_runtime_probe.py',
        'dynamic_view.py','search_view.py')]
    for relative in overlays:
        target=root/relative;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(project/relative,target)
    shutil.copyfile(project/'experiment/test_intention/static_ti_runtime_probe.py',root/'experiment/test_intention/matched_runtime_probe.py')
    subprocess.run([sys.executable,'-B','-c',
                    'from experiment.test_intention import static_ti_experiment'],cwd=root,check=True)
    bench=root/first30.BENCH_REL
    progress(output,'BUILDING_E_F_STATIC_MATERIALS_NO_MODELS',bases=0,total_bases=22)
    publication={};completed=[]
    def build(base):
        pair=root/'experiment-artifacts/static-ti'/base
        if MATERIAL_ROOT is None:
            result=bundle.build_pair(bench/'batch/baselines'/base/'repository',base,pair,
                oldroot/'experiment-artifacts/dynamic/D2'/base)
        else:
            shutil.copytree(MATERIAL_ROOT/base, pair)
            manifests={mode:bundle.validate(pair/mode) for mode in GROUPS.values()}
            if any(m['base_sha'] != base or m['search_version'] != bundle.reader.SEARCH_VERSION
                   for m in manifests.values()):
                raise ValueError('Published BM25 base/version mismatch')
            if len({m['canonical_content_sha256'] for m in manifests.values()}) != 1:
                raise ValueError('Paired static TI differs')
            result={'source':str(MATERIAL_ROOT/base), 'modes':{
                mode:{'manifest_sha256':first30.sha(pair/mode/'manifest.json'),
                      'canonical_content_sha256':m['canonical_content_sha256']}
                for mode,m in manifests.items()}}
        return base,result
    bases=sorted({r['base_sha'] for r in rows})
    with ThreadPoolExecutor(max_workers=2) as pool:
        for base,result in pool.map(build,bases):
            publication[base]=result;completed.append(base)
            progress(output,'BUILDING_E_F_STATIC_MATERIALS_NO_MODELS',bases=len(completed),total_bases=len(bases))
    full.write(output/'materials.json',publication)
    template = (root/oldplan['configs']['E'] if GENERATION == 2 else
                bench/'batch/experiments/dynamic-d2-first30-20261116-v1.json')
    config_template=json.loads(bundle.read_bytes(template))
    configs={}
    for group,mode in GROUPS.items():
        config=json.loads(json.dumps(config_template))
        artifacts={base:{'path':(root/'experiment-artifacts/static-ti'/base/mode/'manifest.json').relative_to(root).as_posix(),
                         'sha256':first30.sha(root/'experiment-artifacts/static-ti'/base/mode/'manifest.json')} for base in bases}
        config.update(experiment_id='static-ti-'+group.lower()+'-first30-'+RUN_DATE+'-v1',
                      test_intention={'entrypoint':'test-intentions/README.md','artifacts':artifacts})
        config.pop('dynamic_trace',None)
        path=bench/'batch/experiments'/('static-ti-'+group.lower()+'-first30-'+RUN_DATE+'-v1.json')
        full.write(path,config);configs[group]=path.relative_to(root).as_posix()
    runtime=bench/'environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates'
    common=tomllib.loads((runtime/'config.toml').read_text());profile=tomllib.loads((runtime/'deepseek-flash.config.toml').read_text())
    if (common['features']['rollout_budget']['limit_tokens']!=100000 or not common['features']['rollout_budget']['enabled']
            or profile['model']!='deepseek-flash' or profile['model_reasoning_effort']!='high'):
        raise ValueError('Unexpected frozen runtime/budgets')
    allowed={str(p) for p in overlays}|{'experiment/test_intention/matched_runtime_probe.py'}
    files={}
    for relative,digest in json.loads(bundle.read_bytes(PREVIOUS/'execution-lock.json'))['files'].items():
        if '/batch/runs/' in relative:continue
        actual=first30.sha(root/relative)
        if relative not in allowed and actual!=digest:raise ValueError('Unexpected runtime drift: '+relative)
        files[relative]=actual
    for relative in allowed|set(configs.values()):files[relative]=first30.sha(root/relative)
    plan={'version':'static-ti-ef2-run-v1' if GENERATION == 2 else 'static-ti-ef-run-v1',
          'generation':GENERATION,'created_at':full.now(),'groups':list(GROUPS),
          'reading_modes':GROUPS,'search_version':bundle.reader.SEARCH_VERSION,
          'prs':oldplan['prs'],'targets':rows,'configs':configs,
          'new_target_count':TOTAL,'total_target_count':TOTAL,'reused_target_count':0,
          'model':'deepseek-flash','effort':'high','rollout_per_target':100000,'timeout_seconds':2700,
          'formal_attempts':1,'max_parallel':3,'budget_policy':'existing_balance_no_topup',
          'scope_source':str(PREVIOUS/'plan.json'),'scope_source_sha256':first30.sha(PREVIOUS/'plan.json'),
          'page2_metric':'successful paged show --page 2 emissions; total, distinct tests and repeats per task/method',
          'material_source':str(MATERIAL_ROOT) if MATERIAL_ROOT else 'base static extraction',
          'agent_inputs':'PR task and base-derived static TI/shared evidence only; no context, gold, historical predictions or target diff'}
    full.write(output/'plan.json',plan)
    full.write(output/'reused-rows.json',{'source':str(PREVIOUS/'plan.json'),'source_sha256':first30.sha(PREVIOUS/'plan.json'),
                                       'groups':{g:[] for g in GROUPS}})
    full.write(output/'authorization.json',{'status':'AUTHORIZED_BY_USER',
        'user_request':'请重新开始E2，F2实验' if GENERATION == 2 else '请你开始两组实验',
        'steering':'保留分页组的第二页展开计数；复用新版 BM25 材料' if GENERATION == 2 else
                   '请你给E组添加一个记录agent对于第二页展开次数的计数器',
        'groups':list(GROUPS),'target_limit':TOTAL,
        'budget_policy':'existing_balance_no_topup','retries_allowed':False,'topup_allowed':False,
        'new_generation_requests':0,'inherited_budget_policy_source':str(PREVIOUS/'authorization.json')})
    full.write(output/'execution-lock.json',{'files':files,'plan_sha256':first30.sha(output/'plan.json'),
                                           'pilot_reuse_sha256':first30.sha(output/'reused-rows.json')})
    progress(output,'SETUP_COMPLETE_NO_MODELS',targets=TOTAL)


def prepare(output):
    plan=full.check(output);root,bench=first30.execution_environment(output)
    from batch.rounds import prepare_round
    refs={}
    for group,relative in plan['configs'].items():
        progress(output,'PREPARING_NO_MODELS',group=group)
        value=prepare_round(root/relative,'static-ti-'+group.lower()+'-'+RUN_DATE+'-001',root=root)
        if value['target_count']!=90:raise ValueError('Expected 90 targets per reading group')
        path=bench/'batch/runs'/value['prepared_id']/'prepared-round.json'
        refs[group]={'prepared_id':value['prepared_id'],'manifest':str(path),'sha256':first30.sha(path)}
        full.write(output/'prepared-groups.json',refs)
    lock=full.read(output/'execution-lock.json')
    for ref in refs.values():lock['files'][Path(ref['manifest']).relative_to(root).as_posix()]=ref['sha256']
    full.write(output/'execution-lock.json',lock);progress(output,'PREPARED_NO_MODELS',targets=TOTAL)


def acceptance(output):
    plan,refs,targets=full.prepared(output);root,bench=first30.execution_environment(output)
    from .matched_completion_acceptance import workspace_files,probe
    from batch.stages import detect_prompt
    from batch.test_intention import static_ti_material_prompt
    paired={};selected={};records=[]
    for row in plan['targets']:
        group,method,base=row['group'],row['method'],row['base_sha']
        _,target=targets[(group,row['task_id'],method)];task=target['task_manifest'].parent
        workspace=task/'runs'/method/'detect/workspace'
        manifest=bundle.validate(workspace/'test-intentions')
        if manifest['reading_mode']!=GROUPS[group]:raise ValueError('Wrong E/F material mode')
        for name,checksum in manifest['builder_files'].items():
            if first30.sha(root/'experiment/test_intention'/name)!=checksum:raise ValueError('Material builder drift')
        source=root/'experiment-artifacts/static-ti'/base/GROUPS[group]/'manifest.json'
        if first30.sha(workspace/'test-intentions/manifest.json')!=first30.sha(source):raise ValueError('Material changed')
        evidence=(first30.sha(task/'experiment-inputs/task.md'),workspace_files(workspace),manifest['canonical_content_sha256'],
                  first30.sha(workspace/'test-intentions/.ti.sqlite3'),first30.sha(workspace/'test-intentions/.dynamic.sqlite3'))
        key=(row['task_id'],method)
        if key in paired and paired[key]!=evidence:raise ValueError('Paired task/base/TI/search/shared differs')
        paired[key]=evidence
        selected.setdefault((group,base,method),(row,target))
        records.append({'group':group,'task_id':row['task_id'],'method':method,'status':'PASS'})
    progress(output,'CONTAINER_PROBES_NO_MODELS',combinations=len(selected))
    with ThreadPoolExecutor(max_workers=3) as pool:
        probes=list(pool.map(lambda pair:probe(output,*pair),selected.values()))
    if any(p['returncode'] or not p['probe'].get('pass') for p in probes):raise ValueError('E/F sandbox probe failed')
    for group,mode in GROUPS.items():
        for method in full.METHODS:
            (output/f'prompt-{group}-{method}.txt').write_text(detect_prompt(method,'testcase-v1')+static_ti_material_prompt(mode))
    full.write(output/'prepared-input-verification.json',{'status':'PASS','targets':records,'paired':len(paired)})
    full.write(output/'offline-acceptance.json',{'status':'PASS','targets':TOTAL,'container_combinations':len(probes),
        'execution_lock_sha256':first30.sha(output/'execution-lock.json'),'provider_requests':0,'credential_mounted_in_probes':False})
    progress(output,'ACCEPTED_READY_FOR_AUTHORIZED_EF2_RUN' if GENERATION == 2 else
             'ACCEPTED_READY_FOR_AUTHORIZED_EF_RUN',targets=TOTAL)


def metrics_snapshot(output):
    rows=[]
    paged = next(group for group,mode in GROUPS.items() if mode=='paged')
    refs=full.read(output/'prepared-groups.json') if (output/'prepared-groups.json').exists() else {}
    if paged in refs:
        prepared=full.read(Path(refs[paged]['manifest']))
        for target in prepared['targets']:
            task=output/'execution-root'/target['task_manifest']['path']
            directory=task.parent/'runs'/target['method']/'detect/planning-artifacts/.ti-usage'/target['run_id']
            saved=task.parent/'runs'/target['method']/'detect/executions'/target['run_id']/'attempt-1/ti-page2-usage.json'
            measurement=full.read(saved) if saved.exists() else usage.summary(directory)
            rows.append({'task_id':target['task_id'],'method':target['method'],**measurement})
    observed=[r for r in rows if r['status'] in ('RECORDED','PARTIAL')]
    return {'group':paged,'tasks_measured':len(observed),'tasks_without_measurement':len(rows)-len(observed),
            'page2_expansions_observed':sum(r['page2_expansions'] for r in observed),
            'distinct_test_exposures':sum(r['distinct_tests'] for r in observed),'rows':rows}


def status(output):
    state=full.status(output)
    state['stage']=full.read(output/'execution-status.json').get('stage') if (output/'execution-status.json').exists() else None
    state['page2_usage']=metrics_snapshot(output)
    return state


def compare(output):
    terminal=full.read(output/'terminal.json')
    if len(terminal['targets'])!=TOTAL:raise ValueError('Full terminal barrier required before labels')
    plan,refs,targets=full.prepared(output);root,bench=first30.execution_environment(output)
    from batch.testcase_metrics import compute,validate,summarize
    groups={};audits=[]
    for group,ref in refs.items():
        if first30.sha(Path(ref['manifest']).parent/'ledger.jsonl')!=terminal['ledgers'][group]:raise ValueError('Terminal ledger changed')
        document=compute(bench,ref['prepared_id']);validate(document,bench);full.verify_set_counts(document)
        rows=document['rows'];methods={m:summarize([r for r in rows if r['method']==m],'testcase') for m in full.METHODS}
        groups[group]={'rows':rows,'methods':methods,'all_task_counts':full.all_task_counts(rows),
                       'macro':{k:sum(v[k+'_macro'] for v in methods.values())/3 for k in ('precision','recall','f1')}}
        full.write(output/f'host-comparison/metrics-{group}.json',document)
    maps={g:{(r['task_id'],r['method']):r for r in value['rows']} for g,value in groups.items()}
    left_group,right_group=GROUPS
    for key,left in maps[left_group].items():
        right=maps[right_group][key]
        if (left['index_sha256'],left['labels_sha256'])!=(right['index_sha256'],right['labels_sha256']):raise ValueError('Paired labels changed')
    for (group,task,method),(_,target) in targets.items():audits.append(dict(full.log_audit(root,target),group=group))
    full.write(output/('host-comparison/results-'+''.join(GROUPS)+'.json'),
               {'groups':groups,'paired_input_check':'PASS','at':full.now()})
    full.write(output/'token-usage-summary.json',{g:full.usage_summary([r for r in audits if r['group']==g]) for g in GROUPS})
    full.write(output/'page2-usage.json',metrics_snapshot(output))
    full.write(output/'completion.json',{'status':'COMPLETE','targets':TOTAL,'groups':list(GROUPS),'at':full.now()})
    progress(output,'COMPLETE',**full.status(output))


def workflow(output):
    if not output.exists():
        setup(output)
        # Subsequent preparation/dispatch imports the isolated, hash-pinned execution code.
        subprocess.run([sys.executable,'-B','-m','experiment.test_intention.static_ti_experiment','workflow',
                        '--output',str(output),'--generation',str(GENERATION)],cwd=output/'execution-root',check=True)
        return
    with (output/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        stop=threading.Event()
        def monitor():
            while not stop.wait(30):
                try:full.write(output/'live-status.json',status(output))
                except (OSError,ValueError,KeyError):pass
        worker=threading.Thread(target=monitor,daemon=True);worker.start()
        try:
            if not (output/'prepared-groups.json').exists():prepare(output)
            if not (output/'offline-acceptance.json').exists():acceptance(output)
            progress(output,'RUNNING_AUTHORIZED_EF2' if GENERATION == 2 else
                     'RUNNING_AUTHORIZED_EF',**full.status(output));full.run(output)
            progress(output,'ALL_TERMINAL_SCORING_ON_HOST');compare(output)
        except BaseException as error:
            progress(output,'STOPPED_INSPECT_REQUIRED',error_type=type(error).__name__,error=str(error),automatic_model_retries=0)
            raise
        finally:
            stop.set();full.write(output/'live-status.json',status(output))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('workflow','status','setup','prepare','acceptance','run','compare'))
    parser.add_argument('--output',type=Path)
    parser.add_argument('--generation',type=int,choices=(1,2),default=1)
    args=parser.parse_args()
    output=(args.output or (OUTPUT.parent/'static-ti-ef2-experiment-20261118-v1' if args.generation==2 else OUTPUT)).resolve()
    configure(output,args.generation)
    actions={'workflow':workflow,'setup':setup,'prepare':prepare,'acceptance':acceptance,'run':full.run,'compare':compare,
             'status':lambda path:print(json.dumps(status(path),ensure_ascii=False))}
    actions[args.action](output)


if __name__=='__main__':main()
