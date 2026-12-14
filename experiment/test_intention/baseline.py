"""baseline: PR title/body plus a byte-verified base file snapshot, native Codex."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path,PurePosixPath
import shutil
import sqlite3
import subprocess
import sys
import threading
import tomllib
import traceback

BASE=Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PARENT=BASE/'b2-experiment-20261120-v1'
OUTPUT=BASE/'baseline-20261122-v1'
PROJECT=Path(__file__).resolve().parents[2]
OLDBENCH=PARENT/'execution-root/sdd-bench/scrapy-sdd'
RUNTIME_REL=Path('environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates')
GROUP='baseline';METHOD='native';VERSION='raw-native-baseline-run-v1'
TECH_DIRS=('.git','.agents','.codex')
MUTEX=threading.Lock();STOP=threading.Event()


def now():return datetime.now(timezone.utc).isoformat()
def read(p):return json.loads(Path(p).read_text())
def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def canonical(v):return hashlib.sha256(json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def write(p,v):
    p=Path(p);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_name(p.name+'.tmp')
    with tmp.open('w') as f:json.dump(v,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
    os.replace(tmp,p)
def stage(out,s,**extra):
    write(out/'execution-status.json',{'at':now(),'stage':s,**extra});print(json.dumps({'stage':s,**extra}),flush=True)
def mark_process(out):
    fields=Path(f'/proc/{os.getpid()}/stat').read_text().split(') ',1)[1].split()
    write(out/'workflow-process.json',{'pid':os.getpid(),'start_ticks':fields[19],'at':now()})


def schedule(plan):
    rows=[r for r in plan['targets'] if r['group']=='B2' and r['method']=='openspec']
    assert len(rows)==len(plan['prs'])==30 and len({r['task_id'] for r in rows})==30
    return [dict(task_id=r['task_id'],pr=r['pr'],base_sha=r['base_sha'],group=GROUP,method=METHOD,order=i+1) for i,r in enumerate(rows)]


def make_prompt(template,title,body):
    assert isinstance(title,str) and isinstance(body,str)
    # Substitute simultaneously: PR text may itself contain either placeholder.
    prefix,rest=template.split('{{PR_TITLE}}');middle,suffix=rest.split('{{PR_BODY}}')
    return prefix+title+middle+body+suffix


def parse_final(text):
    value=json.loads(text)
    if not isinstance(value,dict) or set(value)!={'testcases'}:raise ValueError('FINAL_FORMAT: expected only testcases')
    ids=value['testcases']
    if not isinstance(ids,list) or any(not isinstance(x,str) for x in ids):raise ValueError('FINAL_FORMAT: testcases must be a string array')
    # Existence, spelling and source identity are evaluated later; do not fix predictions.
    return sorted(set(ids))


def snapshot(source,destination,base):
    actual=subprocess.check_output(['git','-C',str(source),'rev-parse','HEAD'],text=True).strip();assert actual==base
    tree=subprocess.check_output(['git','-C',str(source),'ls-tree','-rz','--full-tree',base])
    destination.mkdir(parents=True);files={}
    for item in tree.split(b'\0'):
        if not item:continue
        info,path=item.split(b'\t',1);mode,kind,oid=info.decode().split();relative=path.decode();parts=PurePosixPath(relative)
        assert not parts.is_absolute() and '..' not in parts.parts and kind=='blob',relative
        src=source/relative;target=destination/relative;target.parent.mkdir(parents=True,exist_ok=True)
        if mode=='120000':
            content=os.readlink(src).encode();assert (target.parent/content.decode()).resolve().is_relative_to(destination.resolve())
            target.symlink_to(content.decode())
        else:
            assert mode in ('100644','100755') and not src.is_symlink(),relative
            content=src.read_bytes();target.write_bytes(content);target.chmod(0o555 if mode=='100755' else 0o444)
        object_hash=hashlib.sha1(b'blob '+str(len(content)).encode()+b'\0'+content).hexdigest()
        assert object_hash==oid,(base,relative)
        files[relative]={'mode':mode,'git_blob':oid,'sha256':hashlib.sha256(content).hexdigest()}
    for name in TECH_DIRS:
        directory=destination/name;assert not directory.exists();directory.mkdir()
    for p in destination.rglob('*'):
        if p.is_dir() and not p.is_symlink():p.chmod(0o555)
    destination.chmod(0o555)
    return {'base_sha':base,'files':files,'technical_empty_directories':list(TECH_DIRS),'git_metadata_exposed':False}


def verify_snapshot(directory,record):
    actual={str(p.relative_to(directory)) for p in directory.rglob('*') if p.is_file() or p.is_symlink()}
    assert actual==set(record['files']),'Snapshot contains missing/extra files'
    for name in TECH_DIRS:assert (directory/name).is_dir() and not any((directory/name).iterdir()),name
    for relative,item in record['files'].items():
        p=directory/relative;content=os.readlink(p).encode() if item['mode']=='120000' else p.read_bytes()
        assert hashlib.sha256(content).hexdigest()==item['sha256'],relative


def prepare(out):
    import copy,yaml
    if out.exists():raise ValueError('Use a fresh baseline root; never overwrite an experiment')
    old=read(PARENT/'plan.json');assert read(PARENT/'completion.json')['status']=='COMPLETE'
    ref=read(PARENT/'prepared-groups.json')['B2'];assert sha(ref['manifest'])==ref['sha256']
    oldtasks=Path(ref['manifest']).parent/'tasks';rows=schedule(old)
    out.mkdir(parents=True);mark_process(out);stage(out,'PREPARING_BASELINE_NO_MODELS')
    root=out/'execution-root';runner=root/'runner';runner.mkdir(parents=True)
    for name in ('baseline.py','baseline_entrypoint.sh','BASELINE_PROMPT.txt','BASELINE_PLAN.md'):
        shutil.copyfile(PROJECT/'experiment/test_intention'/name,runner/name)
    usage=runner/'frozen_usage';usage.mkdir();(usage/'__init__.py').write_text('')
    for name in ('token_usage.py','core.py'):shutil.copyfile(OLDBENCH/'batch'/name,usage/name)
    runtime=root/'runtime';shutil.copytree(OLDBENCH/RUNTIME_REL,runtime)
    cfg=tomllib.loads((runtime/'config.toml').read_text());profile=tomllib.loads((runtime/'deepseek-flash.config.toml').read_text())
    assert cfg['features']['rollout_budget']['limit_tokens']==100000
    assert cfg['features']['rollout_budget']['reminder_at_remaining_tokens']==[25000,10000]
    assert cfg['features']['multi_agent'] is False and cfg['features']['memories'] is False
    assert profile['model']=='deepseek-flash' and profile['model_reasoning_effort']=='high'
    sys.path.insert(0,str(OLDBENCH));from batch.stages import _formal_launch
    launch=_formal_launch(False).replace('--color never','--skip-git-repo-check --add-dir /scratch --output-last-message /output/final-response.txt --color never')
    (root/'launcher.txt').write_text(launch)
    template=(runner/'BASELINE_PROMPT.txt').read_text();repos={};checks=[]
    for row in rows:
        base=row['base_sha'];original=oldtasks/row['task_id']
        if base not in repos:
            directory=root/'repositories'/base;record=snapshot(original/'runs/openspec/detect/workspace',directory,base)
            recordpath=root/'repository-manifests'/(base+'.json');write(recordpath,record)
            repos[base]={'path':str(directory),'manifest':str(recordpath),'sha256':sha(recordpath),'file_count':len(record['files'])}
    for number,row in enumerate(rows,1):
        original=oldtasks/row['task_id'];target=out/'tasks'/row['task_id']/METHOD;target.mkdir(parents=True)
        task=read(original/'task.json');assert task['baseline']['base_sha']==row['base_sha']
        title,body=task['title'],task['body'];assert isinstance(title,str) and isinstance(body,str)
        write(target/'task-input.json',{'title':title,'body':body});(target/'prompt.txt').write_text(make_prompt(template,title,body))
        scratch=target/'scratch';scratch.mkdir()
        for name in TECH_DIRS:(scratch/name).mkdir()
        output=target/'output';output.mkdir()
        config=yaml.safe_load((original/'compose.yaml').read_text())
        agent=config['services']['openspec-detect-agent'];proxy=config['services']['openspec-detect-proxy']
        agent['entrypoint']=['/bin/sh','/run/baseline-entrypoint.sh'];agent['profiles']=['native-detect'];proxy['profiles']=['native-detect']
        agent['depends_on']={'native-detect-proxy':agent['depends_on']['openspec-detect-proxy']}
        env=agent['environment']
        for name in list(env):
            if name.startswith('SDD_') or name=='BASH_ENV':env.pop(name)
        env['PATH']='/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/bin:/bin'
        agent['labels']={'experiment':GROUP,'method':METHOD,'task':row['task_id']}
        volumes=[]
        for v in agent['volumes']:
            if '/.codex/' in v['target']:
                v['source']=str(runtime/Path(v['source']).relative_to(OLDBENCH/RUNTIME_REL));volumes.append(v)
        volumes += [dict(type='bind',source=repos[row['base_sha']]['path'],target='/workspace',read_only=True),
                    dict(type='bind',source=str(scratch),target='/scratch',read_only=False),
                    dict(type='bind',source=str(output),target='/output',read_only=False),
                    dict(type='bind',source=str(runner/'baseline_entrypoint.sh'),target='/run/baseline-entrypoint.sh',read_only=True),
                    dict(type='bind',source=str(runtime/'model-catalogs/deepseek-flash/models.json'),target='/home/bench/.codex/model-catalogs/deepseek-flash/models.json',read_only=True)]
        agent['volumes']=volumes
        agent['tmpfs'] += ['/opt/sdd-tools:ro,nosuid,nodev,noexec,size=1m','/workspace/.codex:rw,nosuid,nodev,noexec,mode=0700,uid=1007,gid=1007,size=1m']
        # Dedicated pools, distinct from B2baseline and each other.
        networks={n:copy.deepcopy(config['networks'][n]) for service in (agent,proxy) for n in service['networks']}
        private=[n for n,v in networks.items() if v.get('internal')];assert len(private)==1
        name=private[0];prefix=f'10.238.{100+number}.'
        networks[name]['ipam']={'config':[{'subnet':prefix+'0/24'}]};agent['networks'][name]={'ipv4_address':prefix+'3'}
        proxy['networks'][name]={'ipv4_address':prefix+'2'};agent['extra_hosts']=['api.deepseek.com='+prefix+'2']
        for v in proxy.get('volumes',[]):
            if not Path(v['source']).is_absolute():v['source']=str((original/v['source']).resolve())
        write(target/'compose.json',{'services':{'native-detect-agent':agent,'native-detect-proxy':proxy},'networks':networks,'secrets':config['secrets']})
        row.update(directory=str(target),input_sha256=sha(target/'task-input.json'),prompt_sha256=sha(target/'prompt.txt'))
        checks.append({'task_id':row['task_id'],'base_sha':row['base_sha'],'only_title_body':True,'base_git_blobs_verified':True})
        stage(out,'PREPARING_BASELINE_NO_MODELS',prepared_targets=number)
    plan={'version':VERSION,'groups':[GROUP],'methods':[METHOD],'created_at':now(),'targets':rows,'prs':old['prs'],'total_target_count':30,
          'model':'deepseek-flash','effort':'high','rollout_per_target':100000,'reminder_remaining':[25000,10000],
          'timeout_seconds':2700,'max_parallel':3,'formal_attempts':1,'repositories':repos,'parent_plan_sha256':sha(PARENT/'plan.json'),
          'agent_inputs':['PR title','PR body','complete base file snapshot'],'git_metadata':False,'TI':False,'SDD':False,
          'delivery':'Native final answer only; normal exit and completed turn; host JSON parsing; invalid identities remain FP',
          'user_authorization':'Q1-Q9 均同意；完整方案后用户明确：请启动试验','raw_source_mounted':True}
    write(out/'plan.json',plan);write(out/'prepared-input-verification.json',{'status':'PASS','tasks':checks,'model_requests':0,'labels_read':False})
    files={}
    for p in root.rglob('*'):
        if p.is_file() and not p.is_symlink():files[str(p)]=sha(p)
    for row in rows:
        d=Path(row['directory'])
        for name in ('compose.json','task-input.json','prompt.txt'):files[str(d/name)]=sha(d/name)
    write(out/'execution-lock.json',{'plan_sha256':sha(out/'plan.json'),'files':files})
    stage(out,'PREPARED_BASELINE_NO_MODELS',prepared_targets=30)


def check(out):
    lock=read(out/'execution-lock.json');assert sha(out/'plan.json')==lock['plan_sha256']
    for path,digest in lock['files'].items():assert sha(path)==digest,path
    plan=read(out/'plan.json');assert sha(PARENT/'plan.json')==plan['parent_plan_sha256']
    for ref in plan['repositories'].values():assert sha(ref['manifest'])==ref['sha256'];verify_snapshot(Path(ref['path']),read(ref['manifest']))
    return plan


PROBE='''import json,os,shutil,subprocess\nfrom pathlib import Path\nassert not Path('/run/secrets/deepseek-api-key').exists()\nassert Path('/workspace/tests').is_dir() and Path('/workspace/scrapy').is_dir()\nfor name in ['test-intentions','openspec','specs','.kiro','.specify','results']:assert not Path('/workspace',name).exists(),name\nfor name in ['.git','.agents','.codex']:assert not any(Path('/workspace',name).iterdir()),name\nassert not Path('/run/sdd-public').exists() and not Path('/task-input').exists()\nassert not any(Path('/opt/sdd-tools').iterdir())\nfor name in ['openspec','specify','cc-sdd']:assert shutil.which(name) is None\nassert os.statvfs('/workspace').f_flag & os.ST_RDONLY\np=Path('/scratch/probe.py');p.write_text('value = 1\\n');p.unlink()\nr=subprocess.run(['codex','exec','--help'],capture_output=True,text=True);assert r.returncode==0,r.stderr;assert '--output-last-message' in r.stdout and '--add-dir' in r.stdout\nr=subprocess.run(['codex','--version'],capture_output=True,text=True);assert r.returncode==0 and '0.153.4' in r.stdout\nprint(json.dumps({'pass':True,'source_only':True,'no_TI':True,'no_git_metadata':True,'no_public_helpers':True,'scratch_writable':True,'native_CLI':r.stdout.strip(),'model_requests':0,'credentials_mounted':False}))\n'''


def verify_networks(out,plan):
    pools=[];created=[]
    for row in plan['targets']:
        doc=read(Path(row['directory'])/'compose.json');private=[v for v in doc['networks'].values() if v.get('internal')];assert len(private)==1
        pool=ipaddress.ip_network(private[0]['ipam']['config'][0]['subnet']);assert not any(pool.overlaps(x) for x in pools);pools.append(pool)
    try:
        for i,pool in enumerate(pools[:3]):
            name=f'baseline-net-probe-{os.getpid()}-{i}';subprocess.run(['docker','network','create','--internal','--subnet',str(pool),name],capture_output=True,text=True,check=True,timeout=30);created.append(name)
    finally:
        for name in created:subprocess.run(['docker','network','rm',name],capture_output=True,timeout=30)
    write(out/'network-acceptance.json',{'status':'PASS','disjoint_pools':len(pools),'simultaneously_created':3,'model_requests':0})


def preflight(out):
    mark_process(out);plan=check(out);verify_networks(out,plan);dest=out/'container-probes';dest.mkdir(exist_ok=True);script=dest/'probe.py';script.write_text(PROBE)
    selected={}
    for row in plan['targets']:selected.setdefault(row['base_sha'],row)
    stage(out,'BASELINE_CONTAINER_PROBES_NO_MODELS')
    for base,row in selected.items():
        record=dest/(base+'.json')
        if record.exists():assert read(record)['status']=='PASS';continue
        config=read(Path(row['directory'])/'compose.json');agent=config['services']['native-detect-agent']
        actual=subprocess.check_output(['docker','image','inspect',agent['image'],'--format','{{.Id}}'],text=True).strip()
        assert actual==read(OLDBENCH/'batch/images'/base/'deployment-lock.json')['images']['agent']['image_id']
        scratch=dest/(base+'-scratch');scratch.mkdir(exist_ok=True)
        for name in TECH_DIRS:(scratch/name).mkdir(exist_ok=True)
        command=['docker','run','--rm','--network','none','--read-only','--user','1007:1007','--cap-drop','ALL']
        for value in agent['security_opt']:command+=['--security-opt',value]
        for value in agent['tmpfs']:command+=['--tmpfs',value]
        for volume in agent['volumes']:
            if '/.codex/' in volume['target']:continue
            source=scratch if volume['target']=='/scratch' else Path(volume['source'])
            command+=['--mount',f'type=bind,source={source},target={volume["target"]}'+(',readonly' if volume.get('read_only') else '')]
        command+=['--mount',f'type=bind,source={script},target=/probe.py,readonly','-e','HOME=/run/sdd-home','-e','CODEX_HOME=/run/sdd-home/.codex',
                  '-e','XDG_CACHE_HOME=/run/sdd-home/.cache','-e','PATH='+agent['environment']['PATH'],'--workdir','/workspace',
                  '--entrypoint','/bin/sh',agent['image'],'/run/baseline-entrypoint.sh','/opt/agent/bwrap/bin/bwrap','--ro-bind','/','/',
                  '--bind','/scratch','/scratch','--tmpfs','/tmp','--dev','/dev','--proc','/proc','--unshare-net','--','/usr/local/bin/python3','/probe.py']
        result=subprocess.run(command,capture_output=True,text=True,timeout=180)
        try:detail=json.loads(result.stdout)
        except ValueError:detail={}
        status='PASS' if result.returncode==0 and detail.get('pass') else 'FAIL'
        write(record,{'status':status,'base_sha':base,'image_id':actual,'returncode':result.returncode,'probe':detail,'stderr':result.stderr[-2500:]})
        assert status=='PASS',result.stdout[-2000:]+result.stderr[-2500:]
        stage(out,'BASELINE_CONTAINER_PROBES_NO_MODELS',checked_bases=len(list(dest.glob('*.json'))),expected_bases=22)
    write(out/'offline-acceptance.json',{'status':'PASS','tasks':30,'base_containers':22,'model_requests':0,'credentials_mounted':False,'TI_present':False,'git_metadata_present':False,'at':now()})
    stage(out,'BASELINE_READY_FOR_AUTHORIZED_RUN')


def key(row):return ':'.join((GROUP,row['task_id'],METHOD))
def journal(out,row,state,detail):
    with MUTEX,sqlite3.connect(out/'ledger.sqlite3') as db:
        if state=='DETECT_RUNNING':
            db.execute('UPDATE targets SET state=?,starts=starts+1,detail=? WHERE key=? AND starts=0',(state,json.dumps(detail),key(row)));assert db.total_changes==1
        else:db.execute('UPDATE targets SET state=?,detail=? WHERE key=?',(state,json.dumps(detail),key(row)))


def run_one(out,row):
    from frozen_usage.token_usage import record_usage
    d=Path(row['directory']);started=now();code=None;error=None;state='FAILED';cli_invoked=False
    command=['docker','compose','-f',str(d/'compose.json'),'--profile','native-detect','--project-name','baseline-'+str(row['pr'])]
    env=dict(os.environ,DEEPSEEK_API_KEY_FILE=str(Path.home()/'.config/sdd-bench/deepseek-api-key'))
    journal(out,row,'DETECT_RUNNING',{'started':started});write(d/'started.json',{'at':started,'attempt':1})
    try:
        rendered=subprocess.run(command+['config'],env=env,capture_output=True,text=True,timeout=120,check=True);(d/'rendered-compose.yaml').write_text(rendered.stdout)
        subprocess.run(command+['up','-d','--wait','--wait-timeout','120','native-detect-proxy'],env=env,capture_output=True,text=True,timeout=200,check=True)
        cli_invoked=True;result=subprocess.run(command+['run','--rm','--no-deps','native-detect-agent','/bin/sh','-c',(out/'execution-root/launcher.txt').read_text()],
                        env=env,input=(d/'prompt.txt').read_text(),capture_output=True,text=True,timeout=2820)
        code=result.returncode;(d/'agent.jsonl').write_text(result.stdout);(d/'agent.stderr.log').write_text(result.stderr);record_usage(d/'agent.jsonl',exit_code=code)
        if code and not result.stdout.strip():STOP.set()
        assert code==0,'PROCESS_FAILED'
        events=[json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        assert any(e.get('type')=='turn.completed' for e in events),'NO_COMPLETED_TURN'
        final=d/'output/final-response.txt';assert final.is_file() and not final.is_symlink(),'NO_FINAL_ANSWER'
        ids=parse_final(final.read_text())
        payload={'schema':'raw-native-baseline-result-v1','task_id':row['task_id'],'method':METHOD,'base_sha':row['base_sha'],
                 'plan_sha256':sha(out/'plan.json'),'testcases':ids,'process_returncode':code,'agent_sha256':sha(d/'agent.jsonl'),
                 'final_answer_sha256':sha(final),'prompt_sha256':sha(d/'prompt.txt')}
        write(d/'sealed-result.json',{**payload,'seal':canonical(payload)});state='DETECT_SEALED'
    except subprocess.TimeoutExpired as e:
        error='WALL_TIMEOUT'
        for name,value in [('agent.jsonl',e.stdout),('agent.stderr.log',e.stderr)]:
            if value:(d/name).write_bytes(value.encode() if isinstance(value,str) else value)
        if (d/'agent.jsonl').exists():record_usage(d/'agent.jsonl',exit_code=124)
    except Exception as e:
        error=type(e).__name__+': '+str(e)[:400]
        if isinstance(e,subprocess.CalledProcessError):(d/'launcher.stderr.log').write_text(e.stderr or '')
        if not cli_invoked or not (d/'agent.jsonl').exists():STOP.set()
    finally:
        try:subprocess.run(command+['down','-v','--remove-orphans'],env=env,capture_output=True,timeout=150)
        except Exception:pass
    detail={'started':started,'ended':now(),'process_returncode':code,'error':error,'cli_invoked':cli_invoked}
    write(d/'outcome.json',{'state':state,**detail});journal(out,row,state,detail);print(json.dumps({'task':key(row),'state':state}),flush=True)


def score(ids,gold):
    ids,gold=set(ids),set(gold);tp=len(ids&gold);fp=len(ids-gold);fn=len(gold-ids);p=tp/len(ids) if ids else 0;r=tp/len(gold) if gold else 0
    return {'tp':tp,'fp':fp,'fn':fn,'precision':p,'recall':r,'f1':2*p*r/(p+r) if p+r else 0}
def summarize(rows):
    positive=[r['metrics'] for r in rows if r['gold_count']];tp=sum(r['metrics']['tp'] for r in rows);fp=sum(r['metrics']['fp'] for r in rows);fn=sum(r['metrics']['fn'] for r in rows)
    return {'tasks':len(rows),'positive_tasks':len(positive),'tp':tp,'fp':fp,'fn':fn,'macro':{k:sum(r[k] for r in positive)/len(positive) for k in ('precision','recall','f1')},
            'micro':{'precision':tp/(tp+fp) if tp+fp else 0,'recall':tp/(tp+fn) if tp+fn else 0,'f1':2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else 0}}


def evaluate(out):
    plan=check(out)
    with sqlite3.connect(out/'ledger.sqlite3') as db:states=dict(db.execute('SELECT key,state FROM targets'))
    assert len(states)==30 and all(s in ('DETECT_SEALED','FAILED') for s in states.values());stage(out,'ALL_TERMINAL_SCORING_ON_HOST')
    # First label access only after every formal target is terminal.
    gold=read(PARENT/'host-comparison/metrics-B2.json');rows=[];usage=[]
    for target in plan['targets']:
        d=Path(target['directory']);ids=[]
        if states[key(target)]=='DETECT_SEALED':
            value=read(d/'sealed-result.json');seal=value.pop('seal');assert canonical(value)==seal;ids=value['testcases']
        task=gold['tasks'][target['task_id']];assert task['base_sha']==target['base_sha'];labels=task['labels']['testcases']
        valid_ids={entry['id'] for entry in task['index']['entries']}
        invalid_ids=sorted(set(ids)-valid_ids)
        rows.append({'task_id':target['task_id'],'pr':target['pr'],'method':METHOD,'state':states[key(target)],'testcases':ids,'invalid_testcases':invalid_ids,'index_sha256':task['index']['index_sha256'],'gold_count':len(labels),'metrics':score(ids,labels)})
        path=d/'token-usage.json';usage.append({'task_id':target['task_id'],'usage':read(path) if path.exists() else None})
    # Historical predictions are host-only comparisons, never an Agent input.
    prior=read(PARENT/'host-comparison/results-B2.json')['B2']['rows']
    control=read(BASE/'b2baseline-20261121-v2/host-comparison/results-B2baseline.json')
    report={'schema':'raw-native-baseline-evaluation-v1','at':now(),'baseline':summarize(rows),'rows':rows,'token_records':usage,
            'B2baseline':control['native'],'B2_by_method':{m:[r for r in prior if r['method']==m] for m in ('openspec','speckit','cc-sdd')},
            'comparison':'30 native tasks paired by PR; historical sequential controls; TI and prompt/workflow both differ from B2baseline; missing usage is not zero-filled'}
    write(out/'host-comparison/results-baseline.json',report);write(out/'completion.json',{'status':'COMPLETE','targets':30,'at':now(),'results_sha256':sha(out/'host-comparison/results-baseline.json')});stage(out,'COMPLETE')


def workflow(out):
    with (out/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if (out/'ledger.sqlite3').exists():raise ValueError('Formal journal exists: no automatic retry')
        mark_process(out)
        try:
            preflight(out);plan=check(out);auth=read(out/'authorization.json')
            assert auth['formal_execution_authorized'] is True and auth['plan_sha256']==sha(out/'plan.json') and auth['target_limit']==30
            keyfile=Path.home()/'.config/sdd-bench/deepseek-api-key';assert keyfile.is_file() and keyfile.stat().st_size>0
            with sqlite3.connect(out/'ledger.sqlite3') as db:
                db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)');db.executemany('INSERT INTO targets VALUES(?,?,?,?)',[(key(r),'PENDING',0,'{}') for r in plan['targets']])
            stage(out,'RUNNING_AUTHORIZED_BASELINE')
            def execute(row):
                if STOP.is_set():raise RuntimeError('Pre-model launch failure: stopped remaining dispatch')
                return run_one(out,row)
            with ThreadPoolExecutor(max_workers=3) as pool:list(pool.map(execute,plan['targets']))
            evaluate(out)
        except BaseException as e:stage(out,'STOPPED_INSPECT_REQUIRED',error=str(e)[:500]);traceback.print_exc();raise


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=('prepare','check','preflight','workflow','evaluate'));p.add_argument('--output',type=Path,default=OUTPUT);args=p.parse_args()
    globals()[args.action](args.output)
