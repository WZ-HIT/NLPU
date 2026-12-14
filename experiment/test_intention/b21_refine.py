"""B21 second pass: isolated TI-only sessions over all ninety frozen B2 outputs."""
import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import traceback

BASE = Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PARENT = BASE / 'b2-experiment-20261120-v1'
OUTPUT = BASE / 'b21-refine-20261121-v1'
PROJECT = Path(__file__).resolve().parents[2]
BENCH_REL = Path('sdd-bench/scrapy-sdd')
OLDROOT = PARENT / 'execution-root'
OLDBENCH = OLDROOT / BENCH_REL
RUNTIME_REL = Path('environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates')
METHODS = ('openspec', 'speckit', 'cc-sdd')
VERSION = 'b21-refine-run-v1'
MUTEX = threading.Lock()
DISPATCH_STOP = threading.Event()


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w') as f:
        json.dump(value, f, ensure_ascii=False, indent=2); f.flush(); os.fsync(f.fileno())
    os.replace(temp, path)


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''): h.update(block)
    return h.hexdigest()


def canonical(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def key(row):
    return ':'.join(('B21', row['task_id'], row['method']))


def stage(output, value, **extra):
    write(output / 'execution-status.json', {'at': now(), 'stage': value, **extra})
    print(json.dumps({'stage': value, **extra}), flush=True)


def load_search(material):
    spec = importlib.util.spec_from_file_location('b21_search_' + material.name, material / 'search_view.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    docs, stats = module.load_index(material)
    return module, {d['id']: d for d in docs}, stats


def shared_list(dynamic, seeds, search, docs, stats, text):
    queries = sorted(set(search.tokens(text)))
    targets, statuses = defaultdict(set), {}
    with sqlite3.connect(dynamic.resolve().as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        for seed in seeds:
            info = db.execute('SELECT status FROM methods WHERE id=?', (seed,)).fetchone()
            statuses[seed] = info[0] if info else 'not_discovered'
            if statuses[seed] != 'complete': continue
            for other, in db.execute('''SELECT DISTINCT b.test_id FROM coverage a
                JOIN coverage b ON a.function=b.function JOIN methods m ON m.id=b.test_id
                WHERE a.test_id=? AND b.test_id!=? AND a.depth<=2 AND b.depth<=2 AND m.status='complete' ''', (seed, seed)):
                if other not in seeds: targets[other].add(seed)
    rows = []
    for identity, roots in targets.items():
        if identity not in docs: raise ValueError('Shared identity absent from frozen B inventory: ' + identity)
        doc = docs[identity]; _, hits = search.matches(doc, queries)
        score = search.score(doc, queries, hits, stats, 'field-bm25-v1')
        rows.append({'id': identity, 'path': doc['path'], 'score': round(score, 8), 'shared_with': sorted(roots)})
    rows.sort(key=lambda r: (-r['score'], r['id']))
    return {'items': rows, 'seed_statuses': statuses, 'query_terms': queries,
            'score_definition': 'B2 field-bm25-v1; all 15 indexed static fields; full-base statistics; fixed PR title/body token clauses; no dynamic bonus'}


def prompt(first, count):
    return (
        'Review which existing test functions/methods need their contents updated for the development task. '
        'Read /task-input/task.md. The first-pass status and selected test IDs are below. '
        'They are fallible predictions, not confirmed answers. Independently retain, remove or add tests '
        'using task requirements and saved static test-intention evidence. Relatedness or shared execution '
        'alone does not establish that a test needs editing. Count parameterized source methods once; '
        'exclude newly added/deleted tests, helpers and renames/moves of the test method itself. '
        'API, annotation, import, mock or constructor maintenance inside an existing method may require edits '
        'even when its behavior is unchanged; do not select a whole file merely because one method is relevant. '
        'This is a new review session, not another SDD specification-generation workflow. '
        'The available material is saved B static TI; no raw repository source is mounted. '
        'Two-layer shared candidates have already been computed once from the first-pass selections. '
        f'The shared list contains {count} unique additional tests, ordered by B2 text relevance score. '
        'Its entrypoint is: python3 /workspace/read.py shared [--offset N] [--limit 20]. '
        'Read further pages as useful; zero-score neighbors remain available. '
        'TI commands: python3 /workspace/read.py show TEST_ID; facts TEST_ID --field calls '
        '(also assertions,assignments,conditions,mock,parameters); maintenance TEST_ID --field imports; '
        'sensitive TEST_ID; point TEST_ID --ref REF; match TEST_ID --ref REF; '
        'search --query TEXT [--query TEXT] [--cursor CURSOR]; files; contexts TEST_ID; relations TEST_ID. '
        'Search and TI paging use the original B defaults and ordering. '
        'Choose the information you need; no separate investigation audit or SDD documents are required. '
        'Do not fetch PRs, diffs or external sources, run tests, install tools, or inspect runtime credentials/configuration. '
        'Use python3 or standard tools if rg is unavailable. '
        'Submit the complete final list, including retained tests, once judgment is complete: '
        'pipe {"testcases":["tests/file.py::Class.test_name"],"reasons":{}} as JSON into '
        'python3 /workspace/read.py submit. Use exact IDs from TI; reasons may contain short TI-based explanations. '
        'An empty testcases list is a valid final judgment. The submit command validates identities and atomically '
        'publishes the result; after SUBMITTED end the session promptly, without another save/check/finalize cycle. '
        'Your native rollout budget is 50000 with a reminder at 10000 remaining. Reserve time for submission; '
        'the wall-time limit is 2700 seconds. Do not estimate remaining tokens from text length. '
        '\nFIRST_PASS:\n' + json.dumps(first, ensure_ascii=False) + '\n'
    )


def prepare(output):
    if output.exists(): raise ValueError('Use a fresh B21 output; never overwrite or relaunch a formal run')
    import yaml
    output.mkdir(parents=True)
    stage(output, 'PREPARING_B21_NO_MODELS')
    oldplan = read(PARENT / 'plan.json')
    parent_completion = read(PARENT / 'completion.json')
    assert parent_completion['status'] == 'COMPLETE' and parent_completion['targets'] == 90
    assert sha(PARENT / 'host-comparison/results-B2.json') == parent_completion['results_sha256']
    ref = read(PARENT / 'prepared-groups.json')['B2']
    assert sha(ref['manifest']) == ref['sha256']
    oldtasks = Path(ref['manifest']).parent / 'tasks'
    oldterminal = read(PARENT / 'terminal.json')['targets']
    rows = [dict(r, group='B21') for r in oldplan['targets'] if r['group'] == 'B2']
    assert len(rows) == 90
    root = output / 'execution-root'; runtime = root / BENCH_REL / RUNTIME_REL
    shutil.copytree(OLDBENCH / RUNTIME_REL, runtime)
    config = runtime / 'config.toml'
    config.write_text(config.read_text().replace('limit_tokens = 100000', 'limit_tokens = 50000').replace('[25000, 10000]', '[10000]'))
    code = root / 'runner'; code.mkdir(parents=True)
    for name in ('b21_refine.py', 'b21_reader.py', 'b21_entrypoint.sh', 'B21_REFINE_PLAN.md'):
        shutil.copyfile(PROJECT / 'experiment/test_intention' / name, code / name)
    sys.dont_write_bytecode = True
    caches, material_refs, dynamic_refs = {}, {}, {}
    for base in sorted({r['base_sha'] for r in rows}):
        source = OLDROOT / 'experiment-artifacts/b2/B2' / base
        material = root / 'materials' / base
        shutil.copytree(source, material, ignore=shutil.ignore_patterns('__pycache__'))
        manifest = read(source / 'manifest.json')
        for name, digest in manifest['files'].items(): assert sha(material / name) == digest
        search, docs, stats = load_search(material); caches[base] = search, docs, stats
        material_refs[base] = {'path': str(material), 'manifest_sha256': sha(material / 'manifest.json')}
        dynamic = BASE / 'g-materials-20261119-v4/materials' / base / '.dynamic.sqlite3'
        if not dynamic.exists(): dynamic = BASE / 'dynamic-d-20261113-v1/materials/D' / base / '.dynamic.sqlite3'
        dynamic_refs[base] = {'path': str(dynamic), 'sha256': sha(dynamic)}
    shapes = Counter()
    for number, row in enumerate(rows, 1):
        task_id, method, base = row['task_id'], row['method'], row['base_sha']
        original = oldtasks / task_id
        target = output / 'tasks' / task_id / method
        workspace = target / 'workspace'; inputs = target / 'inputs'; results = target / 'results'
        for directory in (workspace / 'test-intentions', workspace / 'results', workspace / '.codex',
                          workspace / '.git', workspace / '.agents', inputs, results, target / 'output'):
            directory.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(code / 'b21_reader.py', workspace / 'read.py')
        source = original / 'runs' / method / 'update/sealed-input/detection-manifest.json'
        state = oldterminal[':'.join(('B2', task_id, method))]['state']
        ids = []
        if source.exists():
            assert state == 'DETECT_SEALED', (task_id, method, state)
            value = read(source); payload = dict(value); seal = payload.pop('seal')
            assert canonical(payload) == seal['payload_sha256']
            assert (value['task_id'], value['method'], value['base_sha']) == (task_id, method, base)
            ids = sorted({item['path'] + '::' + symbol for item in value['candidates'] for symbol in item['symbols']})
            first_state = 'SEALED_NONEMPTY' if ids else 'SEALED_EMPTY'
            row['first_manifest_sha256'] = sha(source)
        else:
            assert state in ('FAILED', 'BLOCKED')
            first_state = 'FAILED_NO_SUBMISSION'
        shapes[first_state] += 1
        row.update(first_state=first_state, first_testcases=ids, directory=str(target), source_state=state)
        write(inputs / 'first.json', {'status': first_state, 'testcases': ids})
        tasktext = (original / 'experiment-inputs/task.md').read_text()
        assert '## Title\n' in tasktext and '## Body\n' in tasktext
        text = tasktext.split('## Title\n', 1)[1].replace('## Body\n', '\n', 1)
        (inputs / 'task.md').write_text('## Development task\n\n' + text)
        search, docs, stats = caches[base]
        shared = shared_list(Path(dynamic_refs[base]['path']), set(ids), search, docs, stats, text)
        write(inputs / 'shared.json', shared)
        row['shared_count'] = len(shared['items'])
        row['initial_prompt'] = prompt(read(inputs / 'first.json'), len(shared['items']))
        (target / 'prompt.txt').write_text(row.pop('initial_prompt'))
        # Preserve image/security/provider routing; replace all project inputs with TI-only mounts.
        composed = yaml.safe_load((original / 'compose.yaml').read_text())
        agent_name, proxy_name = method + '-detect-agent', method + '-detect-proxy'
        services = {name: composed['services'][name] for name in (agent_name, proxy_name)}
        agent = services[agent_name]
        agent['entrypoint'] = ['/bin/sh', '/run/b21-entrypoint.sh']
        agent['volumes'] = [v for v in agent['volumes'] if v['target'] in ('/workspace', '/output', '/task-input') or '/.codex/' in v['target']]
        replacements = {'/workspace': workspace, '/output': target / 'output', '/task-input': inputs}
        for volume in agent['volumes']:
            dest = volume['target']
            volume['source'] = str(replacements[dest]) if dest in replacements else str(runtime / Path(volume['source']).relative_to(OLDBENCH / RUNTIME_REL))
        agent['volumes'] += [
            {'type': 'bind', 'source': str(code/'b21_entrypoint.sh'), 'target': '/run/b21-entrypoint.sh', 'read_only': True},
            {'type': 'bind', 'source': material_refs[base]['path'], 'target': '/workspace/test-intentions', 'read_only': True},
            {'type': 'bind', 'source': str(results), 'target': '/workspace/results', 'read_only': False},
            {'type': 'bind', 'source': str(runtime / 'model-catalogs/deepseek-flash/models.json'), 'target': '/home/bench/.codex/model-catalogs/deepseek-flash/models.json', 'read_only': True}]
        agent.setdefault('tmpfs', []).append('/workspace/.codex:rw,nosuid,nodev,noexec,mode=0700,uid=1007,gid=1007,size=1m')
        proxy = services[proxy_name]
        for volume in proxy.get('volumes', []):
            if not Path(volume['source']).is_absolute(): volume['source'] = str((original / volume['source']).resolve())
        networks = {name for service in services.values() for name in service.get('networks', {})}
        composed = {'services': services, 'networks': {n: composed['networks'][n] for n in networks}, 'secrets': composed['secrets']}
        write(target / 'compose.json', composed)
        if number % 9 == 0: stage(output, 'PREPARING_B21_NO_MODELS', prepared_targets=number)
    assert sum(shapes.values()) == 90 and shapes['FAILED_NO_SUBMISSION'] == 14
    plan = {'version': VERSION, 'groups': ['B21'], 'created_at': now(), 'targets': rows, 'prs': oldplan['prs'],
            'total_target_count': 90, 'model': oldplan['model'], 'effort': oldplan['effort'],
            'rollout_per_target': 50000, 'reminder_remaining': [10000], 'max_parallel': 3, 'timeout_seconds': 2700,
            'formal_attempts': 1, 'first_states': dict(shapes), 'materials': material_refs,
            'dynamic_sources': dynamic_refs, 'parent_plan_sha256': sha(PARENT / 'plan.json'),
            'user_authorization': '请再在B2上进行B21实验', 'raw_source_mounted': False,
            'query_rule': 'All unique B2 tokens of PR title/body; original B2 scoring with full-base statistics',
            'search_order': 'unchanged B2', 'fallback': 'B2 formal prediction when second pass does not submit; otherwise original failure remains failure'}
    write(output / 'plan.json', plan)
    immutable = {}
    for directory in (root, output / 'tasks'):
        for path in directory.rglob('*'):
            if path.is_file() and not any(part in ('results', 'output', '__pycache__') for part in path.relative_to(output).parts):
                immutable[str(path)] = sha(path)
    write(output / 'execution-lock.json', {'plan_sha256': sha(output / 'plan.json'), 'files': immutable})
    stage(output, 'PREPARED_B21_NO_MODELS', prepared_targets=90)


def check(output):
    lock = read(output / 'execution-lock.json')
    assert sha(output / 'plan.json') == lock['plan_sha256']
    for name, digest in lock['files'].items(): assert sha(name) == digest, name
    plan = read(output / 'plan.json')
    assert sha(PARENT / 'plan.json') == plan['parent_plan_sha256']
    for ref in plan['dynamic_sources'].values(): assert sha(ref['path']) == ref['sha256']
    return plan


def docker_env():
    env = dict(os.environ)
    env['DEEPSEEK_API_KEY_FILE'] = str(Path.home() / '.config/sdd-bench/deepseek-api-key')
    return env


def compose(row):
    return ['docker', 'compose', '-f', str(Path(row['directory']) / 'compose.json'), '--profile', row['method']+'-detect', '--project-name',
            'b21-' + str(row['pr']) + '-' + row['method']]


PROBE = '''import json,subprocess,sys\nfrom pathlib import Path\nassert not Path('/run/secrets/deepseek-api-key').exists()\nassert not Path('/workspace/tests').exists() and not Path('/workspace/scrapy').exists()\nassert not Path('/data2/wangzuohit/NLPU-experiments').exists()\nsys.path.insert(0,'/workspace/test-intentions')\nimport sqlite3\nwith sqlite3.connect('file:/workspace/test-intentions/.evidence.sqlite3?mode=ro',uri=True) as db: identity=db.execute('select id from tests order by id limit 1').fetchone()[0]\ndef call(*a):\n p=subprocess.run([sys.executable,'/workspace/read.py',*a],capture_output=True,text=True);assert p.returncode==0,p.stdout+p.stderr;return json.loads(p.stdout)\nassert call('show',identity)['items']\nassert call('search','--query',identity)['items']\ncall('facts',identity,'--field','calls')\nshared=call('shared'); assert len(shared['items'])<=20\np=subprocess.run([sys.executable,'/workspace/read.py','source',identity],capture_output=True,text=True);assert p.returncode!=0\np=subprocess.run([sys.executable,'/workspace/read.py','submit'],input='{"testcases":[]}',capture_output=True,text=True);assert p.returncode==0,p.stdout+p.stderr\nassert Path('/workspace/results/final.json').is_file()\ntry: Path('/workspace/test-intentions/write-forbidden').write_text('x')\nexcept OSError: pass\nelse: raise AssertionError('TI writable')\nprint(json.dumps({'pass':True,'TI_only':True,'source_blocked':True,'search_unchanged':True,'submission':True,'no_credentials':True,'network':'none'}))\n'''


def preflight(output):
    plan = check(output)
    stage(output, 'B21_CONTAINER_PROBES_NO_MODELS')
    destination = output / 'container-probes'; destination.mkdir(exist_ok=True)
    probe_script = destination / 'probe.py'; probe_script.write_text(PROBE)
    # Frozen probe bytes are host-only and never model inputs.
    selected = {}
    for row in plan['targets']: selected.setdefault(row['base_sha'], row)
    for base, row in selected.items():
        record_path = destination / (base + '.json')
        if record_path.exists():
            assert read(record_path)['status'] == 'PASS'; continue
        target = Path(row['directory']); config = read(target / 'compose.json')
        agent = config['services'][row['method'] + '-detect-agent']
        image = agent['image']; actual = subprocess.check_output(['docker','image','inspect',image,'--format','{{.Id}}'], text=True).strip()
        expected = read(OLDBENCH / 'batch/images' / base / 'deployment-lock.json')['images']['agent']['image_id']
        assert actual == expected
        results = destination / (base + '-results'); results.mkdir(exist_ok=True); results.chmod(0o777)
        command = ['docker','run','--rm','--network','none','--read-only','--user','1007:1007','--cap-drop','ALL']
        for option in agent['security_opt']: command += ['--security-opt',option]
        command += ['--tmpfs','/tmp:rw,nosuid,nodev,mode=1777,size=256m',
                    '--tmpfs','/run/sdd-home:rw,nosuid,nodev,mode=0700,uid=1007,gid=1007,size=64m',
                    '-e','HOME=/run/sdd-home','-e','CODEX_HOME=/run/sdd-home/.codex',
                    '-e','XDG_CACHE_HOME=/run/sdd-home/.cache','-e','PYTHONDONTWRITEBYTECODE=1','--workdir','/workspace']
        mounts = [(target/'workspace','/workspace'),(Path(plan['materials'][base]['path']),'/workspace/test-intentions'),(target/'inputs','/task-input'),(probe_script,'/probe.py')]
        mounts.append((output/'execution-root/runner/b21_entrypoint.sh','/run/b21-entrypoint.sh'))
        for source, dest in mounts: command += ['--mount',f'type=bind,source={source},target={dest},readonly']
        command += ['--mount',f'type=bind,source={results},target=/workspace/results','--entrypoint','/bin/sh',image,
                    '/run/b21-entrypoint.sh','/opt/agent/bwrap/bin/bwrap',
                    '--ro-bind','/','/','--bind','/workspace/results','/workspace/results','--tmpfs','/tmp','--dev','/dev','--proc','/proc','--unshare-net','--','/usr/local/bin/python3','/probe.py']
        run = subprocess.run(command, capture_output=True, text=True, timeout=180)
        try: value = json.loads(run.stdout)
        except ValueError: value = {'pass':False}
        record = {'status':'PASS' if run.returncode == 0 and value.get('pass') else 'FAIL','base_sha':base,
                  'image_id':actual,'probe':value,'returncode':run.returncode,'stderr':run.stderr[-2000:]}
        write(record_path,record)
        if record['status'] != 'PASS': raise ValueError('Container probe failed: ' + base + ': ' + run.stdout[-2000:] + run.stderr[-2000:])
        stage(output, 'B21_CONTAINER_PROBES_NO_MODELS', checked_bases=len(list(destination.glob('*.json'))), expected_bases=22)
    for row in plan['targets']:
        config = read(Path(row['directory']) / 'compose.json')
        mounts = config['services'][row['method']+'-detect-agent']['volumes']
        assert all('/baseline/' not in v['source'] and '/update/sealed-input' not in v['source'] for v in mounts)
        assert any(v['target']=='/workspace/test-intentions' and v['read_only'] for v in mounts)
        target = Path(row['directory'])
        for writable in (target/'results',target/'output'): writable.chmod(0o777)
    write(output / 'offline-acceptance.json', {'status':'PASS','tasks':90,'base_containers':22,
          'source_absent':True,'model_requests':0,'credentials_mounted':False,'at':now()})
    stage(output, 'B21_READY_FOR_AUTHORIZED_RUN')


def journal(output, row, state, detail):
    with MUTEX:
        with sqlite3.connect(output/'ledger.sqlite3') as db:
            if state == 'DETECT_RUNNING':
                db.execute('UPDATE targets SET state=?,starts=starts+1,detail=? WHERE key=? AND starts=0', (state,json.dumps(detail),key(row)))
                assert db.total_changes == 1
            else: db.execute('UPDATE targets SET state=?,detail=? WHERE key=?',(state,json.dumps(detail),key(row)))


def run_one(output, row):
    from b21_reader import validate
    from batch.stages import _formal_launch
    from batch.token_usage import record_usage
    directory = Path(row['directory']); agent = row['method']+'-detect-agent'; proxy = row['method']+'-detect-proxy'
    command = compose(row); env = docker_env(); started = now()
    journal(output,row,'DETECT_RUNNING',{'started':started})
    write(directory/'started.json',{'at':started,'key':key(row),'attempt':1})
    status, code, error = 'FAILED', None, None
    try:
        rendered = subprocess.run(command+['config'],env=env,text=True,capture_output=True,check=True,timeout=120)
        (directory/'rendered-compose.yaml').write_text(rendered.stdout)
        subprocess.run(command+['up','-d','--wait','--wait-timeout','120',proxy],env=env,check=True,capture_output=True,timeout=200)
        launch = _formal_launch(False).replace('--color never','--skip-git-repo-check --color never')
        result = subprocess.run(command+['run','--rm','--no-deps',agent,'/bin/sh','-c',launch],env=env,
                                input=(directory/'prompt.txt').read_text(),text=True,capture_output=True,timeout=2820)
        code = result.returncode
        (directory/'agent.jsonl').write_text(result.stdout)
        (directory/'agent.stderr.log').write_text(result.stderr)
        record_usage(directory/'agent.jsonl',exit_code=code)
        if code and not result.stdout.strip():
            DISPATCH_STOP.set()
            error = 'PRE_MODEL_LAUNCH_FAILURE; stopped further dispatch'
    except subprocess.TimeoutExpired as e:
        error = 'WALL_TIMEOUT'
        for name,value in [('agent.jsonl',e.stdout),('agent.stderr.log',e.stderr)]:
            if value: (directory/name).write_bytes(value.encode() if isinstance(value,str) else value)
        if (directory/'agent.jsonl').exists(): record_usage(directory/'agent.jsonl',exit_code=124)
    except Exception as e:
        error = type(e).__name__ + ': ' + str(e)[:300]
    finally:
        try: subprocess.run(command+['down','-v','--remove-orphans'],env=env,capture_output=True,timeout=150)
        except Exception: pass
    try:
        if (directory/'results/final.json').exists():
            value = validate(read(directory/'results/final.json'), Path(read(output/'plan.json')['materials'][row['base_sha']]['path']))
            payload = {'schema':'b21-second-pass-v1','task_id':row['task_id'],'method':row['method'],'base_sha':row['base_sha'],
                       'plan_sha256':sha(output/'plan.json'),'first_manifest_sha256':row.get('first_manifest_sha256'),
                       'first_state':row['first_state'],'testcases':value['testcases'],'reasons':value['reasons'],
                       'input_sha256':sha(directory/'inputs/shared.json'),'prompt_sha256':sha(directory/'prompt.txt'),
                       'agent_sha256':sha(directory/'agent.jsonl') if (directory/'agent.jsonl').exists() else None,
                       'process_returncode':code,'submitted':True}
            write(directory/'sealed-result.json',{**payload,'seal':canonical(payload)})
            status = 'DETECT_SEALED'
    except Exception as e: error = 'INVALID_SUBMISSION: ' + str(e)[:250]
    detail = {'started':started,'ended':now(),'process_returncode':code,'error':error,'submitted':status=='DETECT_SEALED',
              'fallback_to_B2':status!='DETECT_SEALED' and row['first_state']!='FAILED_NO_SUBMISSION'}
    write(directory/'outcome.json',{'state':status,**detail})
    journal(output,row,status,detail)
    print(json.dumps({'B21':key(row),'state':status,'at':now()}),flush=True)


def score(ids, gold):
    ids, gold = set(ids), set(gold)
    tp, fp, fn = len(ids & gold), len(ids - gold), len(gold - ids)
    p = tp/len(ids) if ids else 0.; r=tp/len(gold) if gold else 0.
    return {'tp':tp,'fp':fp,'fn':fn,'precision':p,'recall':r,'f1':2*p*r/(p+r) if p+r else 0.}


def summarize(rows, name):
    selected=[r[name] for r in rows if r['gold_count']]
    tp=sum(r[name]['tp'] for r in rows);fp=sum(r[name]['fp'] for r in rows);fn=sum(r[name]['fn'] for r in rows)
    return {'tasks':len(rows),'positive_tasks':len(selected),'tp':tp,'fp':fp,'fn':fn,
            'macro':{k:sum(r[k] for r in selected)/len(selected) if selected else None for k in ('precision','recall','f1')},
            'micro':{'precision':tp/(tp+fp) if tp+fp else 0,'recall':tp/(tp+fn) if tp+fn else 0,'f1':2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else 0}}


def evaluate(output):
    plan=check(output)
    with sqlite3.connect(output/'ledger.sqlite3') as db:
        states={k:s for k,s in db.execute('SELECT key,state FROM targets')}
    assert len(states)==90 and all(s in ('FAILED','DETECT_SEALED') for s in states.values())
    stage(output,'ALL_TERMINAL_SCORING_ON_HOST')
    # Labels are first read only after the all-terminal barrier.
    gold_doc=read(PARENT/'host-comparison/metrics-B2.json')
    rows=[];usage=[]
    for target in plan['targets']:
        directory=Path(target['directory']); submitted=states[key(target)]=='DETECT_SEALED'
        if submitted:
            sealed=read(directory/'sealed-result.json');payload=dict(sealed);seal=payload.pop('seal');assert canonical(payload)==seal
            ids=sealed['testcases']
        else:ids=target['first_testcases']
        gold=gold_doc['tasks'][target['task_id']]['labels']['testcases']
        assert gold_doc['tasks'][target['task_id']]['base_sha']==target['base_sha']
        first=target['first_testcases'];add=set(ids)-set(first);delete=set(first)-set(ids);g=set(gold)
        rows.append({'task_id':target['task_id'],'pr':target['pr'],'method':target['method'],'first_state':target['first_state'],
                     'second_state':states[key(target)],'final_state':'FAILED' if not submitted and target['first_state']=='FAILED_NO_SUBMISSION' else 'SUBMITTED' if submitted else 'B2_FALLBACK',
                     'first_testcases':first,'final_testcases':ids,'gold_count':len(gold),'B2':score(first,gold),'B21':score(ids,gold),
                     'added_TP':len(add&g),'added_FP':len(add-g),'removed_TP':len(delete&g),'removed_FP':len(delete-g)})
        path=directory/'token-usage.json'
        usage.append({'task_id':target['task_id'],'method':target['method'],'usage':read(path) if path.exists() else None})
    result={'schema':'b21-evaluation-v1','at':now(),'comparison':'same B2 predictions reused; no no-shared second-pass control',
            'groups':{k:summarize(rows,k) for k in ('B2','B21')},'first_states':{s:summarize([r for r in rows if r['first_state']==s],'B21') for s in plan['first_states']},
            'second_submission_count':sum(r['second_state']=='DETECT_SEALED' for r in rows),'rows':rows,
            'changes':{k:sum(r[k] for r in rows) for k in ('added_TP','added_FP','removed_TP','removed_FP')},
            'token_records':usage,'first_stage_tokens':read(PARENT/'token-usage-summary.json')['B2'],
            'usage_note':'Missing/partial usage is never zero-filled; cached input and reasoning are subsets; rollout is not provider total.'}
    write(output/'host-comparison/results-B21.json',result)
    write(output/'completion.json',{'status':'COMPLETE','targets':90,'at':now(),'results_sha256':sha(output/'host-comparison/results-B21.json')})
    stage(output,'COMPLETE')


def workflow(output):
    with (output/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if (output/'ledger.sqlite3').exists(): raise ValueError('Formal journal exists; do not restart/retry')
        fields=Path(f'/proc/{os.getpid()}/stat').read_text().split(') ',1)[1].split()
        write(output/'workflow-process.json',{'pid':os.getpid(),'start_ticks':fields[19],'at':now()})
        try:
            preflight(output)
            plan=check(output)
            keyfile=Path(docker_env()['DEEPSEEK_API_KEY_FILE'])
            assert keyfile.is_file() and keyfile.stat().st_size>0
            write(output/'authorization.json',{'user_instruction':'请再在B2上进行B21实验','at':now(),'groups':['B21'],'targets':90,
                  'plan_sha256':sha(output/'plan.json'),'existing_balance_only':True,'retries':0,'topup':False})
            with sqlite3.connect(output/'ledger.sqlite3') as db:
                db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
                db.executemany('INSERT INTO targets VALUES(?,?,?,?)',[(key(r),'PENDING',0,'{}') for r in plan['targets']])
            stage(output,'RUNNING_AUTHORIZED_B21_REFINE')
            def queue(method):
                for row in plan['targets']:
                    if DISPATCH_STOP.is_set(): raise RuntimeError('Pre-model launcher failed; no further dispatch')
                    if row['method']==method: run_one(output,row)
            with ThreadPoolExecutor(max_workers=3) as pool: list(pool.map(queue,METHODS))
            evaluate(output)
        except BaseException as e:
            stage(output,'STOPPED_INSPECT_REQUIRED',error=str(e)[:500]);traceback.print_exc();raise


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('prepare','workflow','check','evaluate'));parser.add_argument('--output',type=Path,default=OUTPUT)
    args=parser.parse_args()
    if args.action=='prepare':prepare(args.output)
    else:
        sys.path.insert(0,str(args.output/'execution-root/runner'))
        sys.path.insert(0,str(OLDBENCH))
        {'workflow':workflow,'check':check,'evaluate':evaluate}[args.action](args.output)
