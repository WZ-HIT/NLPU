"""Fresh, paired B0/B1 runs over frozen B; no G runtime or recovery is used."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import shutil
import sys
import tomllib
from . import first30,matched_completion as full,b01_materials as materials
from .stage_b_bundle import checked

PROJECT=Path(__file__).resolve().parents[2]
BASE=materials.BASE
PARENT=materials.PARENT
PUBLICATION=materials.OUTPUT
OUTPUT=BASE/'b0-b1-experiment-20261120-v1'
GROUPS=('B0','B1')
VERSION='b-field-weights-paired-run-v1'

def configure(output):
    full.OUTPUT=output;full.GROUPS=GROUPS
    full.TOTAL=full.NEW=180;full.REUSED=0

def progress(output,stage,**extra):
    value={'at':full.now(),'stage':stage,**extra}
    full.write(output/'execution-status.json',value)
    print(json.dumps(value,ensure_ascii=False),flush=True)

def schedule(original):
    rows=[r for r in original['targets'] if r['group']=='B']
    assert len(rows)==90
    first=['B0']*45+['B1']*45;random.Random(20261120).shuffle(first)
    result=[]
    for row,lead in zip(rows,first):
        for position,group in enumerate([lead,'B1' if lead=='B0' else 'B0'],1):
            result.append(dict(row,group=group,pilot=False,order=len(result)+1,position=position))
    return result

def setup(output):
    if output.exists():raise ValueError('Use fresh B0/B1 output')
    accepted=full.read(PUBLICATION/'acceptance.json')
    assert accepted['status']=='PASS' and accepted['base_count']==22
    original=full.read(PARENT/'plan.json');targets=schedule(original)
    output.mkdir(parents=True);progress(output,'COPYING_B_RUNTIME_NO_MODELS')
    oldroot=PARENT/'execution-root';root=output/'execution-root'
    def ignore(directory,names):
        relative=Path(directory).relative_to(oldroot).as_posix()
        excluded=set(names)&{'__pycache__','.pytest_cache'}
        if relative=='sdd-bench/scrapy-sdd/batch':excluded|=set(names)&{'runs'}
        if relative=='experiment-artifacts':excluded|=set(names)
        return excluded
    shutil.copytree(oldroot,root,ignore=ignore)
    changed=[Path('experiment/test_intention')/n for n in
             ['b01_experiment.py','b01_materials.py','b01_workflow.py','b01_runtime_probe.py','B0_B1_EXPERIMENT_PLAN.md']]
    for relative in changed:
        target=root/relative;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(PROJECT/relative,target)
    probe_path=Path('experiment/test_intention/matched_runtime_probe.py')
    shutil.copyfile(PROJECT/'experiment/test_intention/b01_runtime_probe.py',root/probe_path)
    allowed={str(p) for p in changed}|{str(probe_path)};files={}
    for relative,digest in full.read(PARENT/'execution-lock.json')['files'].items():
        if '/batch/runs/' in relative or relative.startswith('experiment-artifacts/'):
            continue
        actual=first30.sha(root/relative)
        if relative not in allowed and actual!=digest:raise ValueError('Frozen B code drift: '+relative)
        files[relative]=actual
    for relative in allowed:files[relative]=first30.sha(root/relative)
    bench=root/first30.BENCH_REL;configs={}
    for group in GROUPS:
        artifacts={}
        for base,pair in accepted['artifacts'].items():
            source=PUBLICATION/'materials'/group/base
            assert first30.sha(source/'manifest.json')==pair[group]['sha256']
            assert checked(source)['material_group']=='B'
            destination=root/'experiment-artifacts/b01'/group/base
            shutil.copytree(source,destination)
            manifest=destination/'manifest.json';relative=manifest.relative_to(root).as_posix()
            artifacts[base]={'path':relative,'sha256':first30.sha(manifest)};files[relative]=first30.sha(manifest)
        config=full.read(root/original['configs']['B'])
        config.update(experiment_id='b-weights-'+group.lower()+'-20261120-v1',prs=original['prs'],
                      test_intention={'entrypoint':'test-intentions/README.md','artifacts':artifacts})
        config.pop('dynamic_trace',None)
        path=bench/'batch/experiments'/('b-weights-'+group.lower()+'-20261120-v1.json')
        full.write(path,config);relative=path.relative_to(root).as_posix()
        files[relative]=first30.sha(path);configs[group]=relative
        progress(output,'COPYING_B_MATERIALS_NO_MODELS',group=group,bases=len(artifacts))
    runtime=bench/'environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates'
    common=tomllib.loads((runtime/'config.toml').read_text())
    profile=tomllib.loads((runtime/'deepseek-flash.config.toml').read_text())
    assert common['features']['rollout_budget']['limit_tokens']==100000
    assert profile['model']=='deepseek-flash' and profile['model_reasoning_effort']=='high'
    sys.path.insert(0,str(bench))
    from batch import stages
    prompts={}
    for method in full.METHODS:
        text=stages.detect_prompt(method,'testcase-v1')+stages.matched_material_prompt('B')
        previous=(full.PILOT/'prompts'/('B-'+method+'.txt')).read_text()
        assert previous in [text,text+'\n'],'B prompt differs from frozen pilot'
        path=root/'experiment-artifacts/b01-prompts'/(method+'.txt');path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(text);relative=path.relative_to(root).as_posix()
        files[relative]=first30.sha(path);prompts[method]={'path':relative,'sha256':first30.sha(path)}
    plan={'version':VERSION,'created_at':full.now(),'groups':list(GROUPS),'prs':original['prs'],
          'targets':targets,'configs':configs,'prompts':prompts,'new_target_count':180,'total_target_count':180,
          'reused_target_count':0,'model':'deepseek-flash','effort':'high','rollout_per_target':100000,
          'timeout_seconds':2700,'formal_attempts':1,'max_parallel':3,'budget_policy':'existing_balance_no_topup',
          'topup_allowed':False,'paired_order_seed':20261120,'weights':{'B0':'original B','B1':materials.WEIGHTS},
          'runtime_parent':str(PARENT),'runtime_parent_plan_sha256':first30.sha(PARENT/'plan.json'),
          'publication':str(PUBLICATION),'publication_sha256':first30.sha(PUBLICATION/'acceptance.json'),
          'agent_inputs':'Original B task/base/static TI and source verification; no target diff, gold, context, G fields or G recovery',
          'comparison':'B1 minus B0, all 30 PR primary; both exclude PR8017 only as secondary sensitivity',
          'source_checkout':{'branch':'experiment/b0-b1-calibrated-bm25-20261120','base_commit':'11b366a'}}
    full.write(output/'plan.json',plan)
    full.write(output/'reused-rows.json',{'source':str(PARENT/'plan.json'),'source_sha256':first30.sha(PARENT/'plan.json'),
                                       'groups':{group:[] for group in GROUPS}})
    full.write(output/'execution-lock.json',{'files':files,'plan_sha256':first30.sha(output/'plan.json'),
                                           'pilot_reuse_sha256':first30.sha(output/'reused-rows.json')})
    full.write(output/'authorization.json',{'status':'PREPARATION_ONLY','groups':list(GROUPS),'target_limit':180,
         'budget_policy':'existing_balance_no_topup','retries_allowed':False,'topup_allowed':False,
         'plan_sha256':first30.sha(output/'plan.json'),'formal_execution_authorized':False})
    progress(output,'SETUP_COMPLETE_NO_MODELS',groups=list(GROUPS),targets=180)

def prepare(output):
    plan=full.check(output);root,bench=first30.execution_environment(output)
    from batch.rounds import prepare_round
    references=full.read(output/'prepared-groups.json') if (output/'prepared-groups.json').exists() else {}
    for group in GROUPS:
        if group in references:continue
        progress(output,'PREPARING_NO_MODELS',group=group)
        manifest=prepare_round(root/plan['configs'][group],'b-weights-'+group.lower()+'-20261120-001',root=root)
        assert manifest['target_count']==90
        path=bench/'batch/runs'/manifest['prepared_id']/'prepared-round.json'
        references[group]={'prepared_id':manifest['prepared_id'],'manifest':str(path),'sha256':first30.sha(path)}
        full.write(output/'prepared-groups.json',references)
        lock=full.read(output/'execution-lock.json');lock['files'][path.relative_to(root).as_posix()]=first30.sha(path)
        for task in (path.parent/'tasks').iterdir():
            for item in task.rglob('*'):
                parts=item.relative_to(task).parts
                if item.is_file() and parts[0] not in ('runs','runtime-inputs') and '__pycache__' not in parts:
                    lock['files'][item.relative_to(root).as_posix()]=first30.sha(item)
        full.write(output/'execution-lock.json',lock)
    progress(output,'PREPARED_NO_MODELS',groups=list(GROUPS),targets=180)

def acceptance(output):
    plan,refs,targets=full.prepared(output);root,bench=first30.execution_environment(output)
    from .matched_completion_acceptance import probe,workspace_files
    from batch import stages
    paired={};selected={};records=[]
    for row in plan['targets']:
        _,target=targets[(row['group'],row['task_id'],row['method'])]
        task=target['task_manifest'].parent;workspace=task/'runs'/row['method']/'detect/workspace'
        manifest=checked(workspace/'test-intentions')
        source=PUBLICATION/'materials'/row['group']/row['base_sha']
        assert first30.sha(workspace/'test-intentions/manifest.json')==first30.sha(source/'manifest.json')
        assert manifest['material_group']=='B' and manifest['representation_format']=='matched-intention-v1'
        for relative,digest in manifest['source_files'].items():assert first30.sha(workspace/relative)==digest
        key=(row['task_id'],row['method']);fingerprint={'files':workspace_files(workspace),'task_md':first30.sha(task/'experiment-inputs/task.md')}
        if key in paired:assert paired[key]==fingerprint,'B0/B1 task/base/SDD mismatch'
        paired[key]=fingerprint
        records.append({'group':row['group'],'task_id':row['task_id'],'method':row['method'],'status':'PASS'})
        selected.setdefault((row['group'],row['base_sha'],row['method']),(row,target))
    for method,ref in plan['prompts'].items():
        assert (root/ref['path']).read_text()==stages.detect_prompt(method,'testcase-v1')+stages.matched_material_prompt('B')
    assert len(selected)==132 and len(paired)==90
    full.write(output/'prepared-input-verification.json',{'status':'PASS','targets':records,'paired_blocks':90,
                  'new_targets':180,'labels_read':False,'identical_B_prompts':True})
    progress(output,'CONTAINER_PROBES_NO_MODELS',combinations=132)
    with ThreadPoolExecutor(max_workers=3) as pool:probes=list(pool.map(lambda pair:probe(output,*pair),selected.values()))
    assert all(x['returncode']==0 and x['probe'].get('pass') and x['probe'].get('weights_verified') for x in probes)
    from batch.stages import _verify_initial_detect_workspace
    for _,target in targets.values():
        _verify_initial_detect_workspace(target['task_manifest'].parent,target['method'],
                         target['task_manifest'].parent/'runs'/target['method']/'detect/workspace')
    full.check(output)
    full.write(output/'offline-acceptance.json',{'status':'PASS','targets':180,'container_combinations':132,
       'execution_lock_sha256':first30.sha(output/'execution-lock.json'),'provider_requests':0,
       'credential_mounted_in_probes':False,'prepared_input_verification_sha256':first30.sha(output/'prepared-input-verification.json')})
    progress(output,'B01_READY_FOR_AUTHORIZED_RUN',targets=180,containers=132)

def run(output):
    if PROJECT.resolve()!=(output/'execution-root').resolve():raise ValueError('Use frozen B0/B1 root')
    auth=full.read(output/'authorization.json')
    assert auth['status']=='AUTHORIZED_BY_USER' and auth['formal_execution_authorized'] is True
    assert auth['plan_sha256']==first30.sha(output/'plan.json') and auth['groups']==list(GROUPS)
    assert auth['target_limit']==180 and auth['retries_allowed'] is False and auth['topup_allowed'] is False
    progress(output,'RUNNING_AUTHORIZED_B01')
    full.run(output);progress(output,'ALL_TERMINAL_SCORING_ON_HOST');compare(output)

def compare(output):
    terminal=full.read(output/'terminal.json')
    if len(terminal['targets'])!=180 or any(r['state'] not in full.TERMINAL for r in terminal['targets'].values()):
        raise ValueError('All 180 outcomes required before host scoring')
    plan,refs,targets=full.prepared(output);root,bench=first30.execution_environment(output)
    from batch.testcase_metrics import compute,validate,summarize
    results={};audits=[]
    for group in GROUPS:
        assert first30.sha(Path(refs[group]['manifest']).parent/'ledger.jsonl')==terminal['ledgers'][group]
        document=compute(bench,refs[group]['prepared_id']);validate(document,bench);full.verify_set_counts(document)
        rows=document['rows'];methods={m:summarize([r for r in rows if r['method']==m],'testcase') for m in full.METHODS}
        positive=[r['testcase'] for r in rows if r['testcase'] is not None]
        results[group]={'rows':rows,'methods':methods,'all_task_counts':full.all_task_counts(rows),
                       'macro':{k:sum(r[k] for r in positive)/len(positive) for k in ['precision','recall','f1']}}
        full.write(output/('host-comparison/metrics-'+group+'.json'),document)
    for key,(_,target) in targets.items():audits.append(dict(full.log_audit(root,target),group=key[0]))
    left={(r['task_id'],r['method']):r for r in results['B0']['rows']}
    assert all(left[(r['task_id'],r['method'])]['labels_sha256']==r['labels_sha256'] and
               left[(r['task_id'],r['method'])]['index_sha256']==r['index_sha256'] for r in results['B1']['rows'])
    sensitivity={}
    excluded={r['task_id'] for r in plan['targets'] if r['pr']==8017}
    for group in GROUPS:
        rows=[r for r in results[group]['rows'] if r['task_id'] not in excluded]
        positive=[r['testcase'] for r in rows if r['testcase'] is not None]
        sensitivity[group]={'all_task_counts':full.all_task_counts(rows),
            'macro':{k:sum(r[k] for r in positive)/len(positive) for k in ['precision','recall','f1']}}
    report={'at':full.now(),'groups':results,'paired_input_check':'PASS',
            'paired_PR_bootstrap_recall':full.paired_bootstrap({'B':results['B0'],'C':results['B1']},seed=20261120),
            'secondary_both_exclude_PR8017':sensitivity,
            'B1_minus_B0_macro':{k:results['B1']['macro'][k]-results['B0']['macro'][k] for k in ['precision','recall','f1']}}
    full.write(output/'host-comparison/results-B0B1.json',report)
    full.write(output/'runtime-audit.json',{'rows':audits,'at':full.now()})
    full.write(output/'token-usage-summary.json',{g:full.usage_summary([x for x in audits if x['group']==g]) for g in GROUPS})
    full.write(output/'completion.json',{'status':'COMPLETE','targets':180,'groups':list(GROUPS),'at':full.now(),
                   'results_sha256':first30.sha(output/'host-comparison/results-B0B1.json')})
    progress(output,'COMPLETE',**full.status(output))

def register_ui(output):
    full.check(output)
    # The existing viewer stays in the original checkout; its registry is host-only.
    path=Path('/home/wangzuohit/NLPU/sdd-bench/scrapy-sdd/batch/viewer/rounds.json')
    registry=full.read(path);entries=[]
    for group in GROUPS:
        identifier='scrapy-ti-'+group.lower()+'-first30-20261120-v1'
        entries.append({'id':identifier,'name':group+'组 · B流程 · '+('原权重' if group=='B0' else '四仓库校准权重'),
            'provider':'test-intention-run-v1','run_root':str(output.resolve()),'plan_sha256':first30.sha(output/'plan.json'),
            'experiment_group':group,'groups':[{'batch_id':identifier,'name':group+' · 30 PR · 三SDD'}]})
    registry['rounds']=entries+[x for x in registry['rounds'] if x['id'] not in {e['id'] for e in entries}]
    full.write(path,registry)
    print(json.dumps({'registered':[x['id'] for x in entries]}),flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['setup','prepare','acceptance','run','compare','register-ui','status'])
    p.add_argument('--output',type=Path,default=OUTPUT);args=p.parse_args();configure(args.output)
    if args.action=='status':print(json.dumps(full.status(args.output)))
    else:globals()[args.action.replace('-','_')](args.output)

if __name__=='__main__':main()
