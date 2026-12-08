"""B2baseline: one native Codex localization session per B2 PR, without SDD."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import traceback

try:
    from . import b21_refine as common
except ImportError:
    import b21_refine as common

BASE = common.BASE
PARENT = BASE/'b2-experiment-20261120-v1'
OUTPUT = BASE/'b2baseline-20261121-v2'
PROJECT = Path(__file__).resolve().parents[2]
BENCH_REL = common.BENCH_REL
OLDBENCH = PARENT/'execution-root'/BENCH_REL
VERSION = 'b2-native-baseline-run-v1'
GROUP = 'B2baseline'
METHOD = 'native'
MUTEX = threading.Lock()
STOP = threading.Event()
read, write, sha, canonical, now = common.read, common.write, common.sha, common.canonical, common.now


def stage(output, state, **extra):
    write(output/'execution-status.json', {'at':now(),'stage':state,**extra})
    print(json.dumps({'stage':state,**extra}),flush=True)


def schedule(plan):
    rows = [r for r in plan['targets'] if r['method']=='openspec' and r['group']=='B2']
    assert len(rows)==len(plan['prs'])==30 and len({r['task_id'] for r in rows})==30
    return [dict(r,group=GROUP,method=METHOD,order=i+1) for i,r in enumerate(rows)]


def native_prompt(stages):
    original=stages.detect_prompt('openspec','testcase-v1')
    boundary=original.index('The output is an object, never an array:')
    text=('Locate existing test functions/methods that need their contents updated for the development task. '
          'Read /task-input/task.md. Do not run tests and do not modify project code or tests. '
          'Use Codex directly to investigate the task, static test intentions and current base source. '
          'Do not invoke SDD tools or generate specification documents. '
          'Your writable result directory is /workspace/results. '
          'Write exactly one detection-draft.json there. '+original[boundary:])
    tool_sentence=('SDD tools openspec/specify/cc-sdd are shell functions loaded by BASH_ENV; '
                   'the interpreter-explicit fallback is python3 /run/sdd-public/tool.py TOOL ARGS. ')
    assert text.count(tool_sentence)==1
    text=text.replace(tool_sentence,'').replace('Complete required SDD planning artifacts. ','')
    text=text.replace('/workspace/openspec/changes','/workspace/results')
    text=text.replace('finish necessary planning, minimal validation and termination',
                      'finish necessary investigation, minimal validation and termination')
    return text+stages.matched_material_prompt('B')


def manifest(directory):
    return {str(p.relative_to(directory)):sha(p) for p in directory.rglob('*') if p.is_file() and not p.is_symlink()}


def native_networks(config, agent, proxy, position):
    """B2 SDD queues shared fixed addresses; native parallel PRs need disjoint pools."""
    import copy
    selected={name for service in (agent,proxy) for name in service.get('networks',{})}
    networks={name:copy.deepcopy(config['networks'][name]) for name in selected}
    private=[name for name,n in networks.items() if n.get('internal')]
    assert len(private)==1
    name=private[0];prefix=f'10.239.{100+position}.'
    networks[name]['ipam']={'config':[{'subnet':prefix+'0/24'}]}
    agent['networks'][name]={'ipv4_address':prefix+'3'}
    proxy['networks'][name]={'ipv4_address':prefix+'2'}
    agent['extra_hosts']=['api.deepseek.com='+prefix+'2']
    return networks


def prepare(output):
    import yaml
    if output.exists():raise ValueError('Use a fresh native baseline root; do not overwrite')
    oldplan=read(PARENT/'plan.json');completion=read(PARENT/'completion.json')
    assert completion['status']=='COMPLETE' and sha(PARENT/'host-comparison/results-B2.json')==completion['results_sha256']
    ref=read(PARENT/'prepared-groups.json')['B2'];assert sha(ref['manifest'])==ref['sha256']
    oldtasks=Path(ref['manifest']).parent/'tasks'
    rows=schedule(oldplan)
    output.mkdir(parents=True);stage(output,'PREPARING_B2BASELINE_NO_MODELS')
    root=output/'execution-root';runner=root/'runner';runner.mkdir(parents=True)
    for name in ('b2baseline.py','b2baseline_entrypoint.sh','b21_refine.py','B2BASELINE_PLAN.md'):
        shutil.copyfile(PROJECT/'experiment/test_intention'/name,runner/name)
    runtime=root/'runtime';shutil.copytree(OLDBENCH/common.RUNTIME_REL,runtime)
    config=tomllib.loads((runtime/'config.toml').read_text());profile=tomllib.loads((runtime/'deepseek-flash.config.toml').read_text())
    assert config['features']['rollout_budget']['limit_tokens']==100000
    assert config['features']['rollout_budget']['reminder_at_remaining_tokens']==[25000,10000]
    assert profile['model']=='deepseek-flash' and profile['model_reasoning_effort']=='high'
    public=root/'public';public.mkdir()
    for name in ('contract.py','decisions.py','judgment.py','draft.schema.json','decision-example.json'):
        shutil.copyfile(OLDBENCH/'batch/public_detect'/name,public/name)
    (public/'shell-env.sh').write_text('export PATH=/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/bin:/bin\nexport DO_NOT_TRACK=1\n')
    sys.path.insert(0,str(OLDBENCH))
    from batch import stages
    text=native_prompt(stages);(root/'prompt.txt').write_text(text)
    materials={};verification=[]
    for base in sorted({r['base_sha'] for r in rows}):
        source=PARENT/'execution-root/experiment-artifacts/b2/B2'/base
        target=root/'materials'/base;shutil.copytree(source,target,ignore=shutil.ignore_patterns('__pycache__'))
        m=read(source/'manifest.json')
        for name,digest in m['files'].items():assert sha(target/name)==digest
        materials[base]={'path':str(target),'manifest_sha256':sha(target/'manifest.json')}
    for number,row in enumerate(rows,1):
        original=oldtasks/row['task_id'];source=original/'runs/openspec/detect/workspace'
        target=output/'tasks'/row['task_id']/METHOD;workspace=target/'workspace'
        def ignore(directory,names):
            skip=set(names)&{'__pycache__','*.pyc'}
            if Path(directory)==source:skip|=set(names)&{'openspec','specs','.kiro','.specify','test-intentions'}
            return skip
        shutil.copytree(source,workspace,symlinks=True,ignore=ignore)
        workspace.chmod(workspace.stat().st_mode | 0o200)
        material=Path(materials[row['base_sha']]['path'])
        (workspace/'test-intentions').mkdir();(workspace/'results').mkdir()
        (workspace/'.codex').mkdir(exist_ok=True);(workspace/'.agents').mkdir(exist_ok=True)
        # Compare all repository files (excluding only generated SDD/TI/git administration).
        def source_manifest(w):
            return {str(p.relative_to(w)):sha(p) for p in w.rglob('*') if p.is_file() and
                    p.relative_to(w).parts[0] not in {'openspec','specs','.kiro','.specify','test-intentions','.git','.codex','.agents','results'}}
        assert source_manifest(source)==source_manifest(workspace)
        for name,digest in read(material/'manifest.json')['source_files'].items():assert sha(workspace/name)==digest
        inputs=target/'inputs';inputs.mkdir();shutil.copyfile(original/'experiment-inputs/task.md',inputs/'task.md')
        for d in ('results','output'):(target/d).mkdir()
        config=yaml.safe_load((original/'compose.yaml').read_text())
        agent=config['services']['openspec-detect-agent'];proxy=config['services']['openspec-detect-proxy']
        agent['entrypoint']=['/bin/sh','/run/native-entrypoint.sh'];agent['profiles']=['native-detect'];proxy['profiles']=['native-detect']
        agent['depends_on']={'native-detect-proxy':agent['depends_on']['openspec-detect-proxy']}
        agent['environment'].update(PATH='/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/bin:/bin',BASH_ENV='/run/sdd-public/shell-env.sh')
        for name in ('SDD_TOOL','SDD_STAGE','SDD_RUN_ID'):agent['environment'].pop(name,None)
        agent['labels']={'experiment':GROUP,'method':METHOD,'task':row['task_id']}
        volumes=[]
        replacements={'/workspace':workspace,'/output':target/'output','/task-input':inputs}
        for v in agent['volumes']:
            dest=v['target']
            if dest in replacements:v['source']=str(replacements[dest]);volumes.append(v)
            elif '/.codex/' in dest:
                v['source']=str(runtime/Path(v['source']).relative_to(OLDBENCH/common.RUNTIME_REL));volumes.append(v)
        volumes += [dict(type='bind',source=str(public),target='/run/sdd-public',read_only=True),
                    dict(type='bind',source=str(runner/'b2baseline_entrypoint.sh'),target='/run/native-entrypoint.sh',read_only=True),
                    dict(type='bind',source=str(material),target='/workspace/test-intentions',read_only=True),
                    dict(type='bind',source=str(target/'results'),target='/workspace/results',read_only=False),
                    dict(type='bind',source=str(runtime/'model-catalogs/deepseek-flash/models.json'),target='/home/bench/.codex/model-catalogs/deepseek-flash/models.json',read_only=True)]
        agent['volumes']=volumes
        agent['tmpfs'] += ['/opt/sdd-tools:ro,nosuid,nodev,noexec,size=1m','/workspace/.codex:rw,nosuid,nodev,noexec,mode=0700,uid=1007,gid=1007,size=1m']
        for v in proxy.get('volumes',[]):
            if not Path(v['source']).is_absolute():v['source']=str((original/v['source']).resolve())
        networks=native_networks(config,agent,proxy,number)
        compose={'services':{'native-detect-agent':agent,'native-detect-proxy':proxy},
                 'networks':networks,'secrets':config['secrets']}
        write(target/'compose.json',compose)
        row.update(directory=str(target),task_sha256=sha(inputs/'task.md'))
        verification.append({'task_id':row['task_id'],'base_sha':row['base_sha'],'source_matches_B2':True,'task_matches_B2':True})
        stage(output,'PREPARING_B2BASELINE_NO_MODELS',prepared_targets=number)
    plan={'version':VERSION,'groups':[GROUP],'methods':[METHOD],'created_at':now(),'targets':rows,'prs':oldplan['prs'],
          'model':oldplan['model'],'effort':oldplan['effort'],'rollout_per_target':100000,'reminder_remaining':[25000,10000],
          'max_parallel':3,'timeout_seconds':2700,'formal_attempts':1,'total_target_count':30,
          'materials':materials,'weights':oldplan['weights'],'parent_plan_sha256':sha(PARENT/'plan.json'),
          'initial_predictions_provided':False,'dynamic_shared_provided':False,'raw_source_mounted':True,
          'sdd_execution':False,'replicates_per_pr':1,'prompt_sha256':sha(root/'prompt.txt'),
          'user_authorization':'请你再准备一组baseline：不调用任何一种sdd只使用原生codex跑一次B2组，命名为B2baseline',
          'delivery':'B2 contract save/finalize; successful process and completed turn; no budget recovery or fallback',
          'comparison_limit':'30 native tasks paired by PR to each B2 SDD separately; not 90 independent native samples'}
    write(output/'plan.json',plan);write(output/'prepared-input-verification.json',{'status':'PASS','tasks':verification,'labels_read':False})
    files={}
    for base_dir in (root,output/'tasks'):
        for p in base_dir.rglob('*'):
            if p.is_file() and not p.is_symlink() and not any(x in ('results','output','__pycache__') for x in p.relative_to(output).parts):files[str(p)]=sha(p)
    write(output/'execution-lock.json',{'plan_sha256':sha(output/'plan.json'),'files':files})
    write(output/'authorization.json',{'formal_execution_authorized':False,'status':'PREPARATION_ONLY','model_requests':0})
    stage(output,'PREPARED_B2BASELINE_NO_MODELS',prepared_targets=30)


def check(output):
    lock=read(output/'execution-lock.json');assert sha(output/'plan.json')==lock['plan_sha256']
    for path,digest in lock['files'].items():assert sha(path)==digest,path
    plan=read(output/'plan.json');assert sha(PARENT/'plan.json')==plan['parent_plan_sha256']
    return plan


PROBE = '''import json,os,shutil,subprocess,sys\nfrom pathlib import Path\nassert not Path('/run/secrets/deepseek-api-key').exists()\nassert not Path('/run/sdd-public/tool.py').exists()\nassert Path('/workspace/tests').is_dir() and Path('/workspace/scrapy').is_dir()\nassert all(not Path('/workspace',p).exists() for p in ['openspec','specs','.kiro','.specify'])\nassert not any(Path('/opt/sdd-tools').iterdir())\nfor name in ['openspec','specify','cc-sdd']:assert shutil.which(name) is None,name\nassert not Path('/task-input/first.json').exists() and not Path('/task-input/shared.json').exists()\nsys.path.insert(0,'/run/sdd-public')\nfrom contract import save_draft,finalize\nvalue={'candidates':[]}\nassert save_draft('/workspace/results',value,[])['status']=='DRAFT_SAVED'\nassert finalize('/workspace/results','/workspace')['status']=='PUBLISHED'\np=subprocess.run([sys.executable,'/workspace/test-intentions/read.py','search','--query','test'],capture_output=True,text=True);assert p.returncode==0,p.stdout+p.stderr;assert json.loads(p.stdout)['items']\nassert os.statvfs('/workspace').f_flag & os.ST_RDONLY\nprint(json.dumps({'pass':True,'source_present':True,'SDD_unavailable':True,'B2_search':True,'contract_roundtrip':True,'model_requests':0,'no_credentials':True}))\n'''


def verify_networks(output,plan):
    import ipaddress
    pools=[]
    for row in plan['targets']:
        doc=read(Path(row['directory'])/'compose.json')
        private=[n for n in doc['networks'].values() if n.get('internal')]
        assert len(private)==1
        pool=ipaddress.ip_network(private[0]['ipam']['config'][0]['subnet'])
        assert not any(pool.overlaps(other) for other in pools),'Native private pools overlap'
        pools.append(pool)
    # Actually allocate three simultaneous bridges without credentials or model containers.
    created=[]
    try:
        for i,pool in enumerate(pools[:3]):
            name=f'b2baseline-net-probe-{os.getpid()}-{i}'
            subprocess.run(['docker','network','create','--internal','--subnet',str(pool),name],capture_output=True,text=True,check=True,timeout=30)
            created.append(name)
    finally:
        for name in created:subprocess.run(['docker','network','rm',name],capture_output=True,timeout=30)
    write(output/'network-acceptance.json',{'status':'PASS','disjoint_private_pools':len(pools),'simultaneous_networks':3,'model_requests':0,'credentials_mounted':False})


def preflight(output):
    plan=check(output);verify_networks(output,plan);destination=output/'container-probes';destination.mkdir(exist_ok=True)
    script=destination/'probe.py';script.write_text(PROBE);selected={}
    for row in plan['targets']:selected.setdefault(row['base_sha'],row)
    stage(output,'B2BASELINE_CONTAINER_PROBES_NO_MODELS')
    for base,row in selected.items():
        record=destination/(base+'.json')
        if record.exists():assert read(record)['status']=='PASS';continue
        config=read(Path(row['directory'])/'compose.json');agent=config['services']['native-detect-agent']
        actual=subprocess.check_output(['docker','image','inspect',agent['image'],'--format','{{.Id}}'],text=True).strip()
        expected=read(OLDBENCH/'batch/images'/base/'deployment-lock.json')['images']['agent']['image_id'];assert actual==expected
        results=destination/(base+'-results');results.mkdir(exist_ok=True);results.chmod(0o777)
        command=['docker','run','--rm','--network','none','--read-only','--user','1007:1007','--cap-drop','ALL']
        for option in agent['security_opt']:command+=['--security-opt',option]
        for spec in agent['tmpfs']:command+=['--tmpfs',spec]
        for v in agent['volumes']:
            if '/.codex/' in v['target']:continue
            source=results if v['target']=='/workspace/results' else Path(v['source'])
            command+=['--mount',f'type=bind,source={source},target={v["target"]}'+(',readonly' if v.get('read_only') else '')]
        command+=['--mount',f'type=bind,source={script},target=/probe.py,readonly','-e','HOME=/run/sdd-home','-e','CODEX_HOME=/run/sdd-home/.codex',
                  '-e','XDG_CACHE_HOME=/run/sdd-home/.cache','-e','PATH='+agent['environment']['PATH'],'--workdir','/workspace',
                  '--entrypoint','/bin/sh',agent['image'],'/run/native-entrypoint.sh','/opt/agent/bwrap/bin/bwrap',
                  '--ro-bind','/','/','--bind','/workspace/results','/workspace/results','--tmpfs','/tmp','--dev','/dev','--proc','/proc','--unshare-net','--','/usr/local/bin/python3','/probe.py']
        run=subprocess.run(command,capture_output=True,text=True,timeout=180)
        try:detail=json.loads(run.stdout)
        except ValueError:detail={}
        status='PASS' if run.returncode==0 and detail.get('pass') else 'FAIL'
        write(record,{'status':status,'base_sha':base,'image_id':actual,'returncode':run.returncode,'probe':detail,'stderr':run.stderr[-2000:]})
        assert status=='PASS',run.stdout[-2000:]+run.stderr[-2000:]
        stage(output,'B2BASELINE_CONTAINER_PROBES_NO_MODELS',checked_bases=len(list(destination.glob('*.json'))),expected_bases=22)
    for row in plan['targets']:
        for name in ('results','output'):(Path(row['directory'])/name).chmod(0o777)
    write(output/'offline-acceptance.json',{'status':'PASS','tasks':30,'base_containers':22,'model_requests':0,'SDD_invocations':0,'at':now()})
    stage(output,'B2BASELINE_READY_FOR_AUTHORIZED_RUN')


def key(row):return ':'.join((GROUP,row['task_id'],METHOD))

def journal(output,row,state,detail):
    with MUTEX,sqlite3.connect(output/'ledger.sqlite3') as db:
        if state=='DETECT_RUNNING':
            db.execute('UPDATE targets SET state=?,starts=starts+1,detail=? WHERE key=? AND starts=0',(state,json.dumps(detail),key(row)));assert db.total_changes==1
        else:db.execute('UPDATE targets SET state=?,detail=? WHERE key=?',(state,json.dumps(detail),key(row)))


def run_one(output,row):
    from batch.stages import _formal_launch
    from batch.token_usage import record_usage
    directory=Path(row['directory']);env=common.docker_env();started=now();code=None;error=None;state='FAILED'
    command=['docker','compose','-f',str(directory/'compose.json'),'--profile','native-detect','--project-name','b2baseline-'+str(row['pr'])]
    journal(output,row,'DETECT_RUNNING',{'started':started});write(directory/'started.json',{'at':started,'attempt':1})
    try:
        rendered=subprocess.run(command+['config'],env=env,capture_output=True,text=True,timeout=120,check=True)
        (directory/'rendered-compose.yaml').write_text(rendered.stdout)
        subprocess.run(command+['up','-d','--wait','--wait-timeout','120','native-detect-proxy'],env=env,capture_output=True,timeout=200,check=True)
        agent_env=['-e','SDD_DETECT_DEADLINE_EPOCH='+str(int(time.time())+2700)]
        run=subprocess.run(command+['run','--rm','--no-deps',*agent_env,'native-detect-agent','/bin/sh','-c',_formal_launch(True)],env=env,
                           input=(output/'execution-root/prompt.txt').read_text(),capture_output=True,text=True,timeout=2820)
        code=run.returncode;(directory/'agent.jsonl').write_text(run.stdout);(directory/'agent.stderr.log').write_text(run.stderr)
        record_usage(directory/'agent.jsonl',exit_code=code)
        if code and not run.stdout.strip():STOP.set();error='PRE_MODEL_LAUNCH_FAILURE'
        assert code==0,'PROCESS_FAILED'
        assert any(json.loads(line).get('type')=='turn.completed' for line in run.stdout.splitlines() if line.startswith('{')),'NO_COMPLETED_TURN'
        final=directory/'results/detection-draft.json';assert final.is_file() and not final.is_symlink(),'NO_FORMAL_SUBMISSION'
        draft=read(final);sys.path.insert(0,str(output/'execution-root/public'));import contract
        checked=contract.validate(draft,directory/'workspace','testcase-v1');assert checked['structure_valid'],'INVALID_DRAFT'
        progress=directory/'results/.detect-progress/progress.json'
        if progress.exists():
            saved=read(progress);assert saved['phase']=='PUBLISHED' and saved['draft']==draft and not saved['pending'],'UNFINISHED_PROGRESS'
        payload={'schema':'b2-native-baseline-result-v1','task_id':row['task_id'],'method':METHOD,'base_sha':row['base_sha'],
                 'plan_sha256':sha(output/'plan.json'),'candidates':draft['candidates'],'process_returncode':code,'agent_sha256':sha(directory/'agent.jsonl'),
                 'identity_valid':checked['identity_valid']}
        write(directory/'sealed-result.json',{**payload,'seal':canonical(payload)});state='DETECT_SEALED'
    except subprocess.TimeoutExpired as e:
        error='WALL_TIMEOUT'
        for name,value in [('agent.jsonl',e.stdout),('agent.stderr.log',e.stderr)]:
            if value:(directory/name).write_bytes(value.encode() if isinstance(value,str) else value)
        if (directory/'agent.jsonl').exists():record_usage(directory/'agent.jsonl',exit_code=124)
    except Exception as e:
        error=type(e).__name__+': '+str(e)[:300]
        if isinstance(e,subprocess.CalledProcessError):
            (directory/'launcher.stderr.log').write_text(e.stderr or '')
        if not (directory/'agent.jsonl').exists():STOP.set()
    finally:
        try:subprocess.run(command+['down','-v','--remove-orphans'],env=env,capture_output=True,timeout=150)
        except Exception:pass
    detail={'started':started,'ended':now(),'process_returncode':code,'error':error}
    write(directory/'outcome.json',{'state':state,**detail});journal(output,row,state,detail)
    print(json.dumps({'task':key(row),'state':state}),flush=True)


def evaluate(output):
    plan=check(output)
    with sqlite3.connect(output/'ledger.sqlite3') as db:states=dict(db.execute('SELECT key,state FROM targets'))
    assert len(states)==30 and all(s in ('DETECT_SEALED','FAILED') for s in states.values())
    stage(output,'ALL_TERMINAL_SCORING_ON_HOST')
    gold=read(PARENT/'host-comparison/metrics-B2.json');prior=read(PARENT/'host-comparison/results-B2.json')['B2']['rows']
    rows=[];usage=[]
    for target in plan['targets']:
        directory=Path(target['directory']);ids=[]
        if states[key(target)]=='DETECT_SEALED':
            value=read(directory/'sealed-result.json');seal=value.pop('seal');assert canonical(value)==seal
            ids=sorted({c['path']+'::'+symbol for c in value['candidates'] for symbol in c['symbols']})
        task=gold['tasks'][target['task_id']];assert task['base_sha']==target['base_sha'];labels=task['labels']['testcases']
        rows.append({'task_id':target['task_id'],'pr':target['pr'],'method':METHOD,'state':states[key(target)],'testcases':ids,'gold_count':len(labels),'native':common.score(ids,labels)})
        path=directory/'token-usage.json';usage.append({'task_id':target['task_id'],'usage':read(path) if path.exists() else None})
    report={'schema':'b2-native-baseline-evaluation-v1','at':now(),'native':common.summarize(rows,'native'),'rows':rows,'token_records':usage,
            'comparison':'Native n=30 versus each B2 SDD n=30 separately; B2 is historical; no native result replication or initial B2 predictions',
            'B2_by_method':{m:[r for r in prior if r['method']==m] for m in ('openspec','speckit','cc-sdd')}}
    write(output/'host-comparison/results-B2baseline.json',report)
    write(output/'completion.json',{'status':'COMPLETE','targets':30,'at':now(),'results_sha256':sha(output/'host-comparison/results-B2baseline.json')})
    stage(output,'COMPLETE')


def workflow(output):
    with (output/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if (output/'ledger.sqlite3').exists():raise ValueError('No automatic formal retries')
        fields=Path(f'/proc/{os.getpid()}/stat').read_text().split(') ',1)[1].split();write(output/'workflow-process.json',{'pid':os.getpid(),'start_ticks':fields[19]})
        try:
            preflight(output);plan=check(output)
            auth=read(output/'authorization.json')
            assert auth['formal_execution_authorized'] is True and auth['plan_sha256']==sha(output/'plan.json'),'Formal execution not authorized for this plan'
            assert Path(common.docker_env()['DEEPSEEK_API_KEY_FILE']).is_file()
            with sqlite3.connect(output/'ledger.sqlite3') as db:
                db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
                db.executemany('INSERT INTO targets VALUES(?,?,?,?)',[(key(r),'PENDING',0,'{}') for r in plan['targets']])
            stage(output,'RUNNING_AUTHORIZED_B2BASELINE')
            def execute(row):
                if STOP.is_set():raise RuntimeError('Pre-model launch failed; inspect before dispatching more tasks')
                return run_one(output,row)
            with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(execute,plan['targets']))
            evaluate(output)
        except BaseException as e:stage(output,'STOPPED_INSPECT_REQUIRED',error=str(e)[:500]);traceback.print_exc();raise


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=('prepare','check','preflight','workflow','evaluate'))
    p.add_argument('--output',type=Path,default=OUTPUT);args=p.parse_args()
    if args.action!='prepare':sys.path.insert(0,str(OLDBENCH))
    globals()[args.action](args.output)
