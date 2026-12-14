"""Prepare and audit the remaining 68 native baseline tasks; execution is gated.

Preparation and preflight never load labels or mount credentials. The original
30-task prompt, launcher, model profile and native final-answer contract are kept.
"""
import argparse
import copy
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tomllib
import types

sys.dont_write_bytecode = True
PROJECT = Path(__file__).resolve().parents[2]
ARTIFACTS = Path('/data2/wangzuohit/NLPU-experiments/test-intention')
FIRST = ARTIFACTS / 'baseline-20261122-v1'
OUTPUT = ARTIFACTS / 'baseline-remaining68-20261126-v1'
BENCH = PROJECT / 'sdd-bench/scrapy-sdd'
VERSION = 'raw-native-baseline-remaining-v1'
BLOCKS = ['scrapy-next30-testcase-v1.json', 'scrapy-remaining38-testcase-v1.json']


def load_helper():
    local = Path(__file__).with_name('baseline_first30.py')
    source = local if local.is_file() else FIRST / 'execution-root/runner/baseline.py'
    module = types.ModuleType('baseline_first30')
    module.__file__ = str(source)
    exec(compile(source.read_text(), str(source), 'exec'), module.__dict__)
    return module


old = load_helper()
read, write, sha, canonical, stage = old.read, old.write, old.sha, old.canonical, old.stage


def require(condition, message):
    if not condition:
        raise ValueError(message)


def schedule(inventory, blocks, first_prs):
    prs = [pr for block in blocks for pr in block['prs']]
    require(len(prs) == len(set(prs)) == 68, 'Expected 68 unique remaining PRs')
    require(not set(prs) & set(first_prs), 'Remaining tasks overlap first 30')
    indexed = {row['pr_id']: row for row in inventory['pull_requests']}
    require(set(prs) | set(first_prs) == set(indexed) and len(indexed) == 98, 'Frozen 98-PR scope differs')
    return [{'task_id': f'scrapy__scrapy__pr{pr}', 'pr': pr,
             'base_sha': indexed[pr]['recorded_base_sha'], 'group': 'baseline', 'method': 'native',
             'order': number, 'global_order': number + 30}
            for number, pr in enumerate(prs, 1)]


def make_compose(template, row, out, image, masks):
    document = copy.deepcopy(template)
    agent = document['services']['native-detect-agent']
    proxy = document['services']['native-detect-proxy']
    root = out / 'execution-root'
    directory = out / 'tasks' / row['task_id'] / 'native'
    agent['image'] = image
    agent['security_opt'] = [f'seccomp={root}/security/seccomp.json' if value.startswith('seccomp=') else value
                             for value in agent['security_opt']]
    agent['entrypoint'] = ['/bin/sh', '/run/baseline-entrypoint.sh']
    agent['labels'] = {'experiment': out.name, 'method': 'native', 'task': row['task_id']}
    mapping = {
        '/workspace': root / 'repositories' / row['base_sha'],
        '/scratch': directory / 'scratch', '/output': directory / 'output',
        '/run/baseline-entrypoint.sh': root / 'runner/baseline_entrypoint.sh',
    }
    for volume in agent['volumes']:
        target = volume['target']
        if target in mapping:
            volume['source'] = str(mapping[target])
        elif '/.codex/' in target:
            volume['source'] = str(root / 'runtime' / target.split('/.codex/', 1)[1])
        else:
            raise ValueError('Unexpected Agent mount: ' + target)
    agent['tmpfs'] += [path + ':ro,nosuid,nodev,noexec,mode=0555,size=1m' for path in masks]
    private = next(name for name, settings in document['networks'].items() if settings.get('internal'))
    prefix = f"10.241.{31 + row['order']}."
    document['networks'][private]['ipam'] = {'config': [{'subnet': prefix + '0/24'}]}
    agent['networks'][private] = {'ipv4_address': prefix + '3'}
    proxy['networks'][private] = {'ipv4_address': prefix + '2'}
    agent['extra_hosts'] = ['api.deepseek.com=' + prefix + '2']
    proxy['volumes'][0]['source'] = str(root / 'security/haproxy.cfg')
    proxy['labels'] = {'experiment': out.name, 'task': row['task_id'], 'role': 'dedicated-proxy'}
    return document


def prepare(out):
    require(not out.exists(), 'Use a fresh output directory')
    first_plan = read(FIRST / 'plan.json')
    require(read(FIRST / 'completion.json')['status'] == 'COMPLETE', 'First batch is incomplete')
    inventory_path = BENCH / 'batch/inventories/scrapy-pr-inventory.json'
    blocks = [read(BENCH / 'batch/experiments' / name) for name in BLOCKS]
    rows = schedule(read(inventory_path), blocks, first_plan['prs'])
    require(len({r['base_sha'] for r in rows}) == 54, 'Expected 54 remaining bases')
    out.mkdir(parents=True)
    root = out / 'execution-root'; runner = root / 'runner'
    runner.mkdir(parents=True)
    shutil.copyfile(__file__, runner / 'baseline_remaining.py')
    for source, name in [(FIRST / 'execution-root/runner/baseline.py', 'baseline_first30.py'),
                         (FIRST / 'execution-root/runner/BASELINE_PROMPT.txt', 'BASELINE_PROMPT.txt'),
                         (FIRST / 'execution-root/runner/baseline_entrypoint.sh', 'baseline_entrypoint.sh')]:
        shutil.copyfile(source, runner / name)
    shutil.copytree(FIRST / 'execution-root/runner/frozen_usage', runner / 'frozen_usage',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    shutil.copytree(FIRST / 'execution-root/runtime', root / 'runtime')
    shutil.copyfile(FIRST / 'execution-root/launcher.txt', root / 'launcher.txt')
    template_path = Path(first_plan['targets'][0]['directory']) / 'compose.json'
    template = read(template_path)
    (root / 'security').mkdir()
    seccomp = next(v.split('=', 1)[1] for v in template['services']['native-detect-agent']['security_opt'] if v.startswith('seccomp='))
    shutil.copyfile(seccomp, root / 'security/seccomp.json')
    shutil.copyfile(template['services']['native-detect-proxy']['volumes'][0]['source'], root / 'security/haproxy.cfg')
    sources = {str(p): sha(p) for p in [inventory_path, FIRST / 'plan.json', template_path,
        FIRST / 'execution-root/launcher.txt', FIRST / 'execution-root/runner/BASELINE_PROMPT.txt']}
    for name in BLOCKS:
        path = BENCH / 'batch/experiments' / name
        sources[str(path)] = sha(path)
        for ref in read(path)['sources']:
            require(sha(PROJECT / ref['path']) == ref['sha256'], 'Frozen selection source changed')
            sources[str(PROJECT / ref['path'])] = ref['sha256']
    repositories = {}; images = {}; checks = []
    for number, row in enumerate(rows, 1):
        base = row['base_sha']
        task_path = BENCH / 'tasks' / row['task_id'] / 'task.json'
        task = read(task_path)
        require(task['baseline']['base_sha'] == base and task['pr_id'] == row['pr'], 'Task/base differs from inventory')
        sources[str(task_path)] = sha(task_path)
        if base not in repositories:
            baseline_lock = BENCH / 'batch/baselines' / base / 'baseline-lock.json'
            deployment_lock = BENCH / 'batch/images' / base / 'deployment-lock.json'
            deployment = read(deployment_lock)
            require(deployment['base_sha'] == base and deployment['baseline_lock_sha256'] == sha(baseline_lock), 'Deployment/base lock differs')
            source = BENCH / 'batch/baselines' / base / 'repository'
            destination = root / 'repositories' / base
            manifest = old.snapshot(source, destination, base)
            manifest_path = root / 'repository-manifests' / (base + '.json')
            write(manifest_path, manifest)
            repositories[base] = {'path': str(destination), 'manifest': str(manifest_path),
                                  'sha256': sha(manifest_path), 'file_count': len(manifest['files'])}
            image = deployment['images']['agent']
            python_version = '.'.join(deployment['versions']['python'].split('.')[:2])
            package_root = f'/usr/local/lib/python{python_version}/site-packages'
            masks = [package_root + '/scrapy', package_root + '/scrapy-' + deployment['versions']['scrapy'] + '.dist-info']
            images[base] = {'tag': image['tag'], 'image_id': image['image_id'], 'masked_paths': masks}
            for path in [baseline_lock, deployment_lock]:
                sources[str(path)] = sha(path)
        directory = out / 'tasks' / row['task_id'] / 'native'
        directory.mkdir(parents=True)
        (directory / 'scratch').mkdir(); (directory / 'output').mkdir()
        for name in old.TECH_DIRS:
            (directory / 'scratch' / name).mkdir()
        require(isinstance(task['title'], str) and isinstance(task['body'], str), 'Task text must be original strings')
        write(directory / 'task-input.json', {'title': task['title'], 'body': task['body']})
        (directory / 'prompt.txt').write_text(old.make_prompt((runner / 'BASELINE_PROMPT.txt').read_text(), task['title'], task['body']))
        compose = make_compose(template, row, out, images[base]['tag'], images[base]['masked_paths'])
        write(directory / 'compose.json', compose)
        row.update(directory=str(directory), input_sha256=sha(directory / 'task-input.json'), prompt_sha256=sha(directory / 'prompt.txt'))
        checks.append({'task_id': row['task_id'], 'base_sha': base, 'title_body_only': True, 'base_git_blobs_verified': True})
        stage(out, 'PREPARING_BASELINE_NO_MODELS', prepared_targets=number, expected_targets=68)
    config = tomllib.loads((root / 'runtime/config.toml').read_text())
    profile = tomllib.loads((root / 'runtime/deepseek-flash.config.toml').read_text())
    require(config['features']['rollout_budget']['limit_tokens'] == 100000, 'Rollout budget changed')
    require(config['features']['rollout_budget']['reminder_at_remaining_tokens'] == [25000, 10000], 'Reminders changed')
    require(profile['model'] == 'deepseek-flash' and profile['model_reasoning_effort'] == 'high', 'Model changed')
    plan = {'version': VERSION, 'groups': ['baseline'], 'methods': ['native'], 'created_at': old.now(),
        'targets': rows, 'prs': [r['pr'] for r in rows], 'total_target_count': 68, 'base_count': 54,
        'first_batch': str(FIRST), 'first_batch_plan_sha256': sha(FIRST / 'plan.json'),
        'model': 'deepseek-flash', 'effort': 'high', 'rollout_per_target': 100000,
        'reminder_remaining': [25000, 10000], 'timeout_seconds': 2700, 'max_parallel': 3, 'formal_attempts': 1,
        'retries': 0, 'topup_allowed': False, 'repositories': repositories, 'images': images,
        'source_sha256': sources, 'agent_inputs': ['PR title', 'PR body', 'complete base file snapshot'],
        'git_metadata': False, 'TI': False, 'SDD': False, 'raw_source_mounted': True,
        'delivery': first_plan['delivery'], 'publication_interface': False,
        'input_isolation_change': 'Mask image-installed Scrapy source and distribution metadata; retain original prompt and native final-answer delivery',
        'authorization': 'Preparation and no-model preflight only; no authorization for formal execution'}
    write(out / 'plan.json', plan)
    write(out / 'prepared-input-verification.json', {'status': 'PASS', 'tasks': checks, 'model_requests': 0, 'labels_read': False})
    write(out / 'authorization.json', {'formal_execution_authorized': False, 'status': 'PREPARATION_ONLY',
        'plan_sha256': sha(out / 'plan.json'), 'target_limit': 68, 'formal_attempts': 1, 'retries': 0, 'topup': False})
    lock = {str(path): sha(path) for path in root.rglob('*') if path.is_file() and not path.is_symlink()}
    for row in rows:
        for name in ['task-input.json', 'prompt.txt', 'compose.json']:
            path = Path(row['directory']) / name; lock[str(path)] = sha(path)
    write(out / 'execution-lock.json', {'plan_sha256': sha(out / 'plan.json'), 'files': lock})
    stage(out, 'PREPARED_BASELINE_NO_MODELS', prepared_targets=68)


def check(out):
    plan = read(out / 'plan.json'); lock = read(out / 'execution-lock.json')
    require(sha(out / 'plan.json') == lock['plan_sha256'], 'Plan changed')
    require(len(plan['targets']) == len(set(plan['prs'])) == 68 and len(plan['repositories']) == 54, 'Scope changed')
    for path, digest in {**plan['source_sha256'], **lock['files']}.items():
        require(sha(path) == digest, 'Frozen input changed: ' + path)
    for ref in plan['repositories'].values():
        old.verify_snapshot(Path(ref['path']), read(ref['manifest']))
    return plan


EXTRA_PROBE = '''
import importlib.metadata, sys
assert not Path('/run/secrets/deepseek_api_key').exists()
masked = json.loads(Path('/probe-input.json').read_text())['masked_paths']
for name in masked:
    p = Path(name)
    assert p.is_dir() and not any(p.iterdir()), name
try:
    distribution = importlib.metadata.distribution('scrapy')
except importlib.metadata.PackageNotFoundError:
    pass
else:
    # An empty masked .dist-info directory is still recognized as a distribution.
    assert distribution.version is None and not list(distribution.metadata.items()) and not distribution.files, 'Image-installed Scrapy metadata is visible'
unexpected = []
for root in ['/usr/local/lib', '/usr/lib', '/opt', '/home', '/root']:
    for parent, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ['node_modules', '__pycache__', '.git']]
        for name in dirs + files:
            if 'scrapy' in name.lower() and str(Path(parent)/name) not in masked:
                unexpected.append(str(Path(parent)/name))
assert not unexpected, unexpected
print(json.dumps({'isolation_pass': True, 'masked_paths': masked,
                  'installed_scrapy_metadata_hidden': True, 'unexpected_scrapy_paths': unexpected}))
'''


def network_preflight(out, plan):
    pools = []
    for target in plan['targets']:
        document = read(Path(target['directory']) / 'compose.json')
        private = [v for v in document['networks'].values() if v.get('internal')]
        require(len(private) == 1, 'Exactly one internal Agent network required')
        pool = ipaddress.ip_network(private[0]['ipam']['config'][0]['subnet'])
        require(not any(pool.overlaps(p) for p in pools), 'Private network pools overlap')
        pools.append(pool)
    existing = subprocess.check_output(['docker', 'network', 'ls', '--format', '{{.ID}}'], text=True).splitlines()
    if existing:
        documents = json.loads(subprocess.check_output(['docker', 'network', 'inspect', *existing], text=True))
        for document in documents:
            for setting in document.get('IPAM', {}).get('Config', []) or []:
                if setting.get('Subnet'):
                    subnet = ipaddress.ip_network(setting['Subnet'])
                    require(not any(subnet.overlaps(pool) for pool in pools), 'Network overlaps an existing Docker subnet')
    created = []
    try:
        for i, pool in enumerate(pools[:3]):
            name = f'baseline68-preflight-{os.getpid()}-{i}'
            subprocess.run(['docker', 'network', 'create', '--internal', '--subnet', str(pool), name], check=True, capture_output=True, timeout=30)
            created.append(name)
    finally:
        for name in created:
            subprocess.run(['docker', 'network', 'rm', name], check=True, capture_output=True, timeout=30)
    write(out / 'network-acceptance.json', {'status': 'PASS', 'disjoint_pools': 68, 'simultaneously_created': 3, 'model_requests': 0})


def preflight(out):
    plan = check(out)
    network_preflight(out, plan)
    probes = out / 'container-probes'; probes.mkdir(exist_ok=True)
    script = probes / 'probe.py'; script.write_text(old.PROBE + EXTRA_PROBE)
    (probes / 'empty-credential-placeholder').write_text('')
    selected = {}
    for row in plan['targets']:
        selected.setdefault(row['base_sha'], row)
    for number, (base, row) in enumerate(selected.items(), 1):
        image = plan['images'][base]
        actual = subprocess.check_output(['docker', 'image', 'inspect', image['tag'], '--format', '{{.Id}}'], text=True).strip()
        require(actual == image['image_id'], 'Pinned image changed')
        directory = Path(row['directory'])
        document = read(directory / 'compose.json'); agent = document['services']['native-detect-agent']
        rendered = subprocess.run(['docker', 'compose', '-f', str(directory / 'compose.json'), '--profile', 'native-detect', 'config'],
            env=dict(os.environ, DEEPSEEK_API_KEY_FILE=str(probes / 'empty-credential-placeholder')), check=True, capture_output=True, text=True, timeout=60)
        (probes / (base + '-compose.yaml')).write_text(rendered.stdout)
        scratch = probes / (base + '-scratch'); scratch.mkdir(exist_ok=True)
        for name in old.TECH_DIRS:
            (scratch / name).mkdir(exist_ok=True)
        probe_input = probes / (base + '-input.json'); write(probe_input, {'masked_paths': image['masked_paths']})
        command = ['docker', 'run', '--rm', '--network', 'none', '--read-only', '--user', '1007:1007', '--cap-drop', 'ALL']
        for option in agent['security_opt']:
            command += ['--security-opt', option]
        for option in agent['tmpfs']:
            command += ['--tmpfs', option]
        for volume in agent['volumes']:
            if '/.codex/' in volume['target']:
                continue
            source = str(scratch) if volume['target'] == '/scratch' else volume['source']
            command += ['--mount', f'type=bind,source={source},target={volume["target"]}' + (',readonly' if volume.get('read_only') else '')]
        command += ['--mount', f'type=bind,source={script},target=/probe.py,readonly',
            '--mount', f'type=bind,source={probe_input},target=/probe-input.json,readonly',
            '-e', 'HOME=/run/sdd-home', '-e', 'CODEX_HOME=/run/sdd-home/.codex', '-e', 'XDG_CACHE_HOME=/run/sdd-home/.cache',
            '-e', 'PATH=' + agent['environment']['PATH'], '--workdir', '/workspace',
            '--entrypoint', '/bin/sh', image['image_id'], '/run/baseline-entrypoint.sh',
            '/opt/agent/bwrap/bin/bwrap', '--ro-bind', '/', '/', '--bind', '/scratch', '/scratch',
            '--tmpfs', '/tmp', '--dev', '/dev', '--proc', '/proc', '--unshare-net', '--', '/usr/local/bin/python3', '/probe.py']
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        try:
            values = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        except ValueError:
            values = []
        passed = result.returncode == 0 and any(v.get('pass') for v in values) and any(v.get('isolation_pass') for v in values)
        write(probes / (base + '.json'), {'status': 'PASS' if passed else 'FAIL', 'base_sha': base,
            'image_id': actual, 'probe': values, 'returncode': result.returncode, 'stderr': result.stderr[-3000:], 'model_requests': 0})
        require(passed, 'Container probe failed: ' + base + ': ' + result.stderr[-1500:])
        stage(out, 'BASELINE_CONTAINER_PROBES_NO_MODELS', checked_bases=number, expected_bases=54)
    # Render each PR configuration, including shared-base tasks, without mounting any secret.
    for row in plan['targets']:
        directory = Path(row['directory'])
        subprocess.run(['docker', 'compose', '-f', str(directory / 'compose.json'), '--profile', 'native-detect', 'config', '--quiet'],
            env=dict(os.environ, DEEPSEEK_API_KEY_FILE=str(probes / 'empty-credential-placeholder')), check=True, capture_output=True, timeout=60)
    check(out)
    write(out / 'offline-acceptance.json', {'status': 'PASS', 'tasks': 68, 'base_containers': 54,
        'compose_configs_checked': 68, 'model_requests': 0, 'credentials_mounted': False, 'labels_read': False,
        'installed_scrapy_masked': True, 'TI_present': False, 'git_metadata_present': False, 'at': old.now()})
    stage(out, 'BASELINE_READY_AWAITING_EXECUTION_AUTHORIZATION', prepared_targets=68)


def authorize_check(out):
    plan = check(out); auth = read(out / 'authorization.json')
    require(auth.get('formal_execution_authorized') is True and auth.get('plan_sha256') == sha(out / 'plan.json')
            and auth.get('target_limit') == 68 and auth.get('formal_attempts') == 1
            and auth.get('retries') == 0 and auth.get('topup') is False, 'Formal execution is not authorized')
    require(read(out / 'offline-acceptance.json')['status'] == 'PASS', 'Offline preflight required')
    return plan


def freeze(out):
    """Finish preparing host-only evaluation and freeze the final, unstarted runner."""
    require(not (out / 'ledger.sqlite3').exists(), 'Cannot refreeze a started run')
    require(not (out / 'offline-acceptance.json').exists(), 'Cannot refreeze an accepted preparation')
    plan = check(out)
    runner = out / 'execution-root/runner'
    shutil.copyfile(__file__, runner / 'baseline_remaining.py')
    package = runner / 'frozen_evaluation'; package.mkdir(exist_ok=True)
    (package / '__init__.py').write_text('')
    frozen_bench = ARTIFACTS / 'b2-experiment-20261120-v1/execution-root/sdd-bench/scrapy-sdd'
    for name in ['core.py', 'testcase_identity.py', 'testcase_labels.py']:
        shutil.copyfile(frozen_bench / 'batch' / name, package / name)
    inventory_path = BENCH / 'batch/inventories/scrapy-pr-inventory.json'
    raw = read(inventory_path)['inputs']['raw']
    raw_path = PROJECT / raw['path']
    require(sha(raw_path) == raw['sha256'], 'Pinned raw evaluation records changed')
    plan['host_only_evaluation'] = {'raw_path': str(raw_path), 'raw_sha256': raw['sha256'],
        'labels_access': 'Only after all 68 outcomes are terminal and predictions are sealed',
        'first_batch_report': str(FIRST / 'host-comparison/results-baseline.json'),
        'first_batch_report_sha256': sha(FIRST / 'host-comparison/results-baseline.json')}
    write(out / 'plan.json', plan)
    authorization = read(out / 'authorization.json')
    require(authorization['formal_execution_authorized'] is False, 'Cannot refreeze authorized execution')
    authorization['plan_sha256'] = sha(out / 'plan.json'); write(out / 'authorization.json', authorization)
    files = {str(path): sha(path) for path in (out / 'execution-root').rglob('*') if path.is_file() and not path.is_symlink()}
    for target in plan['targets']:
        for name in ['compose.json', 'prompt.txt', 'task-input.json']:
            path = Path(target['directory']) / name; files[str(path)] = sha(path)
    write(out / 'execution-lock.json', {'plan_sha256': sha(out / 'plan.json'), 'files': files})
    stage(out, 'FROZEN_BASELINE_NO_MODELS', prepared_targets=68)


def evaluate(out):
    """Host-only scoring after the complete terminal barrier; no new model calls."""
    plan = check(out)
    require('host_only_evaluation' in plan, 'Evaluation was not frozen')
    with sqlite3.connect(f'file:{out}/ledger.sqlite3?mode=ro', uri=True) as db:
        states = dict(db.execute('SELECT key,state FROM targets'))
    require(len(states) == 68 and all(states.get(old.key(t)) in ['DETECT_SEALED', 'FAILED'] for t in plan['targets']), 'All 68 outcomes must be terminal')
    predictions = []
    for target in plan['targets']:
        directory = Path(target['directory']); ids = []
        if states[old.key(target)] == 'DETECT_SEALED':
            result = read(directory / 'sealed-result.json'); payload = dict(result); digest = payload.pop('seal')
            require(canonical(payload) == digest and result['plan_sha256'] == sha(out / 'plan.json')
                and result['base_sha'] == target['base_sha'] and result['task_id'] == target['task_id'], 'Prediction seal mismatch')
            ids = result['testcases']
        predictions.append({'task_id': target['task_id'], 'pr': target['pr'], 'base_sha': target['base_sha'],
                            'method': 'native', 'state': states[old.key(target)], 'testcases': ids})
    sealed = {'targets': 68, 'predictions': predictions, 'plan_sha256': sha(out / 'plan.json')}
    sealed['seal'] = canonical(sealed)
    prediction_path = out / 'predictions-manifest.json'
    if prediction_path.exists():
        require(read(prediction_path) == sealed, 'Previously sealed predictions changed')
    else:
        write(prediction_path, sealed)
    # Gold is opened only below this complete, persisted prediction barrier.
    evaluation = plan['host_only_evaluation']; raw_path = Path(evaluation['raw_path'])
    require(sha(raw_path) == evaluation['raw_sha256'], 'Pinned raw records changed')
    sys.path.insert(0, str(out / 'execution-root/runner'))
    from frozen_evaluation.testcase_identity import inventory
    from frozen_evaluation.testcase_labels import build_labels
    records = {}
    for line in raw_path.read_text().splitlines():
        if line.strip():
            record = json.loads(line)
            if record.get('repo') == 'scrapy/scrapy' and record.get('pr_id') in plan['prs']:
                require(record['pr_id'] not in records, 'Ambiguous raw PR record')
                records[record['pr_id']] = record
    require(set(records) == set(plan['prs']), 'Raw record scope differs')
    indexes = {}; rows = []; usage = []
    for target in predictions:
        base = target['base_sha']
        if base not in indexes:
            indexes[base] = inventory(Path(plan['repositories'][base]['path']), base)
        index = indexes[base]; labels = build_labels(records[target['pr']], index)
        require(labels['complete'], 'Incomplete labels: ' + target['task_id'])
        ids = target['testcases']; gold = labels['testcases']
        valid = {entry['id'] for entry in index['entries']}
        rows.append(dict(target, invalid_testcases=sorted(set(ids) - valid), index_sha256=index['index_sha256'],
            gold_count=len(gold), metrics=old.score(ids, gold)))
        path = out / 'tasks' / target['task_id'] / 'native/token-usage.json'
        usage.append({'task_id': target['task_id'], 'usage': read(path) if path.is_file() else None})
    first_report = Path(evaluation['first_batch_report'])
    require(sha(first_report) == evaluation['first_batch_report_sha256'], 'Historical first-batch report changed')
    historical = read(first_report)['rows']
    require(len(historical) == 30 and not {r['pr'] for r in historical} & set(plan['prs']), 'Combined PR scope differs')
    combined = historical + rows
    report = {'schema': 'raw-native-baseline-evaluation-v1', 'at': old.now(), 'baseline': old.summarize(rows),
        'rows': rows, 'token_records': usage, 'combined_98': old.summarize(combined),
        'first_batch_report_sha256': sha(first_report), 'prediction_seal': sealed['seal'],
        'comparison_limit': 'Historical sequential batches; new batch masks image-installed Scrapy; first30 unchanged; usage missing is not zero-filled'}
    write(out / 'host-comparison/results-baseline.json', report)
    write(out / 'completion.json', {'status': 'COMPLETE', 'targets': 68, 'at': old.now(),
        'results_sha256': sha(out / 'host-comparison/results-baseline.json')})
    stage(out, 'COMPLETE', targets=68)


def workflow(out):
    # Check authorization before any model, credential or journal access.
    plan = authorize_check(out)
    with (out / 'supervisor.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not (out / 'ledger.sqlite3').exists(), 'Formal journal exists; no automatic retries')
        preflight(out)
        sys.path.insert(0, str(out / 'execution-root/runner'))
        with sqlite3.connect(out / 'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
            db.executemany('INSERT INTO targets VALUES(?,?,?,?)', [(old.key(row), 'PENDING', 0, '{}') for row in plan['targets']])
        stage(out, 'RUNNING_AUTHORIZED_BASELINE')
        def execute(row):
            if old.STOP.is_set():
                old.journal(out, row, 'FAILED', {'error': 'DISPATCH_STOPPED', 'cli_invoked': False})
                return
            old.run_one(out, row)
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(execute, plan['targets']))
        evaluate(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'freeze', 'check', 'preflight', 'workflow', 'evaluate'])
    parser.add_argument('--output', type=Path, default=OUTPUT)
    args = parser.parse_args()
    globals()[args.action](args.output.resolve())


if __name__ == '__main__':
    main()
