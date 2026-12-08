"""Independent, gold-free audit of a prepared remaining-68 baseline batch."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

DEFAULT = Path('/data2/wangzuohit/NLPU-experiments/test-intention/baseline-remaining68-20261126-v1')


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def audit(out):
    plan = read(out / 'plan.json'); lock = read(out / 'execution-lock.json')
    require(sha(out / 'plan.json') == lock['plan_sha256'], 'Plan hash differs')
    first = Path(plan['first_batch']); first_plan = read(first / 'plan.json')
    require(sha(first / 'plan.json') == plan['first_batch_plan_sha256'], 'First-batch plan changed')
    inventory_paths = [Path(p) for p in plan['source_sha256'] if p.endswith('/batch/inventories/scrapy-pr-inventory.json')]
    require(len(inventory_paths) == 1, 'Expected one frozen inventory')
    project = inventory_paths[0].parents[4]
    bench = project / 'sdd-bench/scrapy-sdd'
    blocks = [read(bench / 'batch/experiments' / name) for name in ['scrapy-next30-testcase-v1.json', 'scrapy-remaining38-testcase-v1.json']]
    ordered = [pr for block in blocks for pr in block['prs']]
    inventory = read(bench / 'batch/inventories/scrapy-pr-inventory.json')
    require(plan['prs'] == ordered and len(set(ordered)) == 68, 'Remaining PR order differs')
    require(not set(ordered) & set(first_plan['prs']) and set(ordered + first_plan['prs']) == {r['pr_id'] for r in inventory['pull_requests']}, 'Original 98-PR partition differs')
    pilots = {}
    for block in blocks:
        for ref in block['sources']:
            require(sha(project / ref['path']) == ref['sha256'], 'Pilot source changed')
            for task in read(project / ref['path'])['tasks']:
                pilots[task['task_id']] = task['task_manifest']
    for path, digest in {**plan['source_sha256'], **lock['files']}.items():
        require(sha(path) == digest, 'Frozen file changed: ' + path)
    verified_files = 0
    for base, ref in plan['repositories'].items():
        manifest = read(ref['manifest'])
        original = read(bench / 'batch/baselines' / base / 'baseline-lock.json')
        expected = {entry['path']: entry['git_object'] for entry in original['checkout_files']}
        require(set(manifest['files']) == set(expected), 'Snapshot file set differs from frozen Git tree')
        repository = Path(ref['path'])
        actual = {p.relative_to(repository).as_posix() for p in repository.rglob('*') if p.is_file() or p.is_symlink()}
        require(actual == set(expected), 'Unexpected snapshot file')
        for name, entry in manifest['files'].items():
            path = repository / name
            data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
            blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
            require(blob == entry['git_blob'] == expected[name], 'Git blob mismatch: ' + name)
            require(hashlib.sha256(data).hexdigest() == entry['sha256'], 'Snapshot content hash differs')
            verified_files += 1
        for name in ['.git', '.agents', '.codex']:
            require((repository / name).is_dir() and not any((repository / name).iterdir()), 'Technical metadata is not empty')
    root = out / 'execution-root'
    for name in ['launcher.txt', 'runtime/config.toml', 'runtime/deepseek-flash.config.toml',
                 'runtime/model-catalogs/deepseek-flash/models.json', 'runner/BASELINE_PROMPT.txt']:
        require((root / name).read_bytes() == (first / 'execution-root' / name).read_bytes(), 'First-batch runtime or prompt changed: ' + name)
    config = tomllib.loads((root / 'runtime/config.toml').read_text())
    require(config['features']['multi_agent'] is False and config['features']['memories'] is False
            and config['web_search'] == 'disabled' and config['sandbox_workspace_write']['network_access'] is False,
            'Model tool/input boundary differs')
    task_rows = []
    for row in plan['targets']:
        ref = pilots[row['task_id']]; source = project / ref['path']; task = read(source)
        require(sha(source) == ref['sha256'], 'Original task manifest changed')
        directory = Path(row['directory']); value = read(directory / 'task-input.json')
        require(value == {'title': task['title'], 'body': task['body']}, 'PR text differs')
        template = (root / 'runner/BASELINE_PROMPT.txt').read_text()
        prefix, rest = template.split('{{PR_TITLE}}'); middle, suffix = rest.split('{{PR_BODY}}')
        expected_prompt = (prefix + task['title'] + middle + task['body'] + suffix).encode('utf-8')
        require((directory / 'prompt.txt').read_bytes() == expected_prompt, 'Actual prompt bytes differ')
        compose = read(directory / 'compose.json'); agent = compose['services']['native-detect-agent']
        require(set(compose['services']) == {'native-detect-agent', 'native-detect-proxy'}, 'Unexpected service')
        allowed = {'/workspace', '/scratch', '/output', '/run/baseline-entrypoint.sh',
            '/run/sdd-home/.codex/config.toml', '/run/sdd-home/.codex/deepseek-flash.config.toml',
            '/run/sdd-home/.codex/model-catalogs/deepseek-flash/models.json',
            '/home/bench/.codex/model-catalogs/deepseek-flash/models.json'}
        require({v['target'] for v in agent['volumes']} == allowed, 'Unexpected or missing Agent mount')
        for volume in agent['volumes']:
            target = volume['target']; require(volume['read_only'] is (target not in {'/scratch', '/output'}), 'Mount permissions differ')
            if target == '/workspace': require(volume['source'] == plan['repositories'][row['base_sha']]['path'], 'Wrong base mount')
        for mask in plan['images'][row['base_sha']]['masked_paths']:
            require(any(v.startswith(mask + ':ro,') for v in agent['tmpfs']), 'Installed Scrapy path is not masked')
        require(not list((directory / 'output').iterdir()), 'Formal output already exists')
        require(not (directory / 'started.json').exists(), 'Formal task was started')
        task_rows.append({'pr': row['pr'], 'global_order': row['global_order'], 'task_id': row['task_id'], 'base_sha': row['base_sha']})
    acceptance = read(out / 'offline-acceptance.json')
    require(acceptance['status'] == 'PASS' and acceptance['base_containers'] == 54 and acceptance['compose_configs_checked'] == 68, 'Offline preflight incomplete')
    for base in plan['repositories']:
        probe = read(out / 'container-probes' / (base + '.json'))
        require(probe['status'] == 'PASS' and probe['image_id'] == plan['images'][base]['image_id'], 'Container probe differs')
    require(read(out / 'authorization.json')['formal_execution_authorized'] is False, 'Unexpected execution authorization')
    require(not (out / 'ledger.sqlite3').exists() and not (out / 'completion.json').exists(), 'Experiment was started')
    # Exercise the actual frozen entry point. Authorization must fail before it can run a model.
    guard = subprocess.run([sys.executable, str(root / 'runner/baseline_remaining.py'), 'workflow', '--output', str(out)],
                           capture_output=True, text=True, timeout=120)
    require(guard.returncode != 0 and 'Formal execution is not authorized' in guard.stderr, 'Execution gate did not reject')
    require(not (out / 'ledger.sqlite3').exists(), 'Execution guard created a journal')
    document = {'status': 'READY_PREPARATION_ONLY', 'target_count': 68, 'base_count': 54,
        'plan_sha256': sha(out / 'plan.json'), 'verified_git_blobs': verified_files,
        'original_pilot_tasks_verified': 68, 'original_texts_verified': 68,
        'prompt_template_identical': True, 'launcher_and_model_config_identical': True,
        'credential_mounts_during_preflight': 0, 'model_requests': 0, 'labels_loaded': False,
        'execution_authorized': False, 'actual_execution_gate_rejected': True, 'tasks': task_rows,
        'scope_limitation': 'Installed Scrapy source/metadata masks are stricter than historical first30; original results are retained'}
    (out / 'readiness.json').write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n')
    return document


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=DEFAULT)
    args = parser.parse_args()
    value = audit(args.output)
    print(json.dumps({k: value[k] for k in ['status', 'target_count', 'base_count', 'verified_git_blobs', 'model_requests']}))
