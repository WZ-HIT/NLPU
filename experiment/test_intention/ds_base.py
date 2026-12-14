"""Frozen, one-request-per-PR BM25 + DeepSeek baseline. Standard library only.

Prepare reads base source and sealed rankings, never labels. Only evaluate()
reads labels, after every target is terminal. No retry, repair or draft recovery.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import tokenize
import urllib.error
import urllib.request

ROOT = Path('/home/wangzuohit/NLPU')
ARTIFACTS = Path('/data2/wangzuohit/NLPU-experiments/test-intention')
BASELINE = ARTIFACTS/'baseline-20261122-v1'
BM25 = ROOT/'output/bm25-localization/scrapy-98pr-20261027-v1'
DEFAULT_OUTPUT = ARTIFACTS/'ds-base-20261122-v1'
GROUP = 'ds-base'
METHOD = 'deepseek-api'
VERSION = 'ds-base-api-run-v1'
ENDPOINT = 'https://api.deepseek.com/responses'
MUTEX = threading.Lock()


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def canonical(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                   separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+'.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf-8')
    temporary.replace(path)


def stage(out, value):
    write(out/'execution-status.json', {'at': now(), 'stage': value})


def request_body(packet, instructions):
    assert set(packet) == {'title', 'body', 'candidates'}
    return {'model': 'deepseek-flash', 'reasoning': {'effort': 'high'},
            'max_output_tokens': 16384, 'instructions': instructions,
            'input': packed(packet), 'store': False,
            'text': {'format': {'type': 'json_object'}}, 'tools': [],
            'stream': False, 'truncation': 'disabled'}


def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('DUPLICATE_JSON_KEY')
        result[key] = value
    return result


def parse_final(text, allowed):
    try:
        value = json.loads(text, object_pairs_hook=strict_object)
    except (ValueError, TypeError) as error:
        raise ValueError('INVALID_JSON') from error
    if (not isinstance(value, dict) or set(value) != {'testcases'}
            or not isinstance(value['testcases'], list)
            or any(not isinstance(x, str) for x in value['testcases'])):
        raise ValueError('INVALID_OUTPUT_SCHEMA')
    if any(x not in allowed for x in value['testcases']):
        raise ValueError('OUT_OF_POOL_ID')
    return list(dict.fromkeys(value['testcases']))


def response_text(value):
    # Reasoning is preserved in raw response, never parsed as a final answer.
    output = value.get('output') if isinstance(value, dict) else None
    if not isinstance(output, list) or any(not isinstance(x, dict) or not isinstance(x.get('type'), str) for x in output):
        raise ValueError('INVALID_PROVIDER_OUTPUT')
    result = []
    for item in output:
        if item['type'] != 'message' or item.get('role', 'assistant') != 'assistant':
            continue
        content = item.get('content')
        if not isinstance(content, list) or any(not isinstance(x, dict) for x in content):
            raise ValueError('INVALID_PROVIDER_CONTENT')
        for part in content:
            if part.get('type') == 'output_text':
                if not isinstance(part.get('text'), str):
                    raise ValueError('INVALID_PROVIDER_TEXT')
                result.append(part['text'])
    return ''.join(result)


def validate_response(value, allowed):
    if not isinstance(value, dict) or value.get('status') != 'completed':
        raise ValueError('PROVIDER_'+str(value.get('status', 'UNKNOWN')).upper()
                         if isinstance(value, dict) else 'INVALID_PROVIDER_RESPONSE')
    text = response_text(value)
    if any(item['type'].endswith('_call') for item in value['output']):
        raise ValueError('UNEXPECTED_TOOL_CALL')
    return parse_final(text, allowed)


def prepare(out):
    if out.exists():
        raise FileExistsError('Use a new execution root; existing evidence is never replaced')
    out.mkdir(parents=True)
    stage(out, 'PREPARING_DS_BASE_NO_MODELS')
    source = Path(__file__).resolve()
    frozen = out/'execution-root/runner'
    frozen.mkdir(parents=True)
    for name in ('ds_base.py', 'DS_BASE_PROMPT.txt', 'DS_BASE_PLAN.md'):
        shutil.copyfile(source.with_name(name), frozen/name)
    parent = read(BASELINE/'plan.json')
    assert len(parent['targets']) == 30 and len(set(parent['prs'])) == 30
    manifest = read(BM25/'manifest.json')
    assert manifest['parameters'] == {'k1': 1.2, 'b': 0.75}
    assert sha(BM25/'predictions-manifest.json') == manifest['predictions_manifest_sha256']
    references = {x['pr_id']: x for x in read(BM25/'predictions-manifest.json')['predictions']}
    instructions = (frozen/'DS_BASE_PROMPT.txt').read_text()
    targets, cache, audits = [], {}, []
    # Rebuild identities on the frozen base, independently of mutable corpus metadata.
    sys.path.insert(0, str(ROOT/'sdd-bench/scrapy-sdd'))
    from batch.testcase_identity import inventory
    for previous in parent['targets']:
        task, pr, base = previous['task_id'], previous['pr'], previous['base_sha']
        repo = BASELINE/'execution-root/repositories'/base
        if base not in cache:
            index = inventory(repo, base)
            assert not index['errors'], 'INCOMPLETE_BASE_INDEX'
            corpus = read(BM25/'corpora'/(base+'.json'))
            assert corpus['index_sha256'] == index['index_sha256']
            entries = {x['id']: x for x in index['entries']}
            for entry in corpus['entries']:
                assert all(entry[k] == entries[entry['id']][k] for k in entries[entry['id']])
            cache[base] = corpus, {x['id']: x for x in corpus['entries']}
        corpus, entries = cache[base]
        ranking_path = BM25/references[pr]['path']
        assert sha(ranking_path) == references[pr]['sha256']
        ranking = json.loads(gzip.decompress(ranking_path.read_bytes()))
        assert ranking['base_sha'] == base and ranking['index_sha256'] == corpus['index_sha256']
        query = read(BM25/'queries'/f'pr-{pr}.json')
        assert set(query) == {'title', 'body'}
        assert query == read(Path(previous['directory'])/'task-input.json')
        assert canonical(query) == ranking['query_sha256']
        prefix = ranking['ranking'][:200]
        assert len(prefix) == 200 and len({x['id'] for x in prefix}) == 200
        assert [x['rank'] for x in prefix] == list(range(1, 201))
        candidates, refs = [], []
        for hit in prefix:
            entry = entries[hit['id']]
            path = repo/entry['path']
            assert path.resolve().is_relative_to(repo.resolve()) and not path.is_symlink()
            data = path.read_bytes()
            assert hashlib.sha256(data).hexdigest() == entry['file_sha256']
            encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
            code = ''.join(data.decode(encoding).splitlines(keepends=True)[entry['start_line']-1:entry['end_line']])
            document = entry['path']+'\n'+entry['qualified_name']+'\n'+code
            assert hashlib.sha256(document.encode()).hexdigest() == entry['document_sha256']
            candidates.append({**hit, 'source': code})
            refs.append({k: entry[k] for k in ('id', 'path', 'start_line', 'end_line', 'file_sha256', 'document_sha256')})
        packet = {**query, 'candidates': candidates}
        directory = out/'tasks'/task/METHOD
        write(directory/'input.json', packet)
        write(directory/'source-references.json', refs)  # Host-only, not request fields.
        write(directory/'request.json', request_body(packet, instructions))
        row = {'task_id': task, 'pr': pr, 'base_sha': base, 'group': GROUP, 'method': METHOD,
               'directory': str(directory), 'input_sha256': sha(directory/'input.json'),
               'request_sha256': sha(directory/'request.json'), 'ranking_sha256': sha(ranking_path),
               'source_references_sha256': sha(directory/'source-references.json')}
        targets.append(row)
        audit = {'task_id': task, 'base_sha': base, 'status': 'PASS', 'candidate_count': 200,
                 'input_characters': len(packed(packet)), 'input_bytes': len(packed(packet).encode()),
                 'index_sha256': corpus['index_sha256'], 'source_hashes_checked': 200}
        write(directory/'preflight.json', audit)
        audits.append(audit)
    plan = {'version': VERSION, 'created_at': now(), 'groups': [GROUP], 'methods': [METHOD],
            'model': 'deepseek-flash', 'effort': 'high', 'max_output_tokens': 16384,
            'rollout_per_target': None, 'max_parallel': 3, 'timeout_seconds': 2700,
            'prs': parent['prs'], 'targets': targets, 'endpoint': ENDPOINT,
            'baseline_plan_sha256': sha(BASELINE/'plan.json'), 'bm25_manifest_sha256': sha(BM25/'manifest.json'),
            'retry_count': 0, 'candidate_count': 200, 'instructions_sha256': sha(frozen/'DS_BASE_PROMPT.txt')}
    write(out/'plan.json', plan)
    write(out/'input-boundary-audit.json', {'status': 'PASS', 'model_requests': 0,
          'request_fields': ['title', 'body', 'candidates'], 'candidates': 6000,
          'base_count': len(cache), 'checks': audits, 'tokens': 'not measured; characters are not tokens',
          'labels_in_requests': False, 'truncation': False})
    files = {str(p.relative_to(out)): sha(p) for p in frozen.iterdir() if p.is_file()}
    for row in targets:
        for name in ('input.json', 'request.json', 'source-references.json', 'preflight.json'):
            p = Path(row['directory'])/name
            files[str(p.relative_to(out))] = sha(p)
    files['plan.json'] = sha(out/'plan.json')
    files['input-boundary-audit.json'] = sha(out/'input-boundary-audit.json')
    write(out/'execution-lock.json', {'files': files, 'at': now()})
    write(out/'offline-acceptance.json', {'status': 'PASS', 'targets': 30, 'sources_checked': 6000,
          'model_requests': 0, 'provider_reference': 'https://api-docs.deepseek.com/api/create-response/',
          'capacity_reference': 'https://api-docs.deepseek.com/quick_start/pricing/',
          'capacity': 'Official 1M context; source packets 158160..243763 UTF-8 bytes, no truncation'})
    stage(out, 'DS_BASE_READY_FOR_AUTHORIZED_RUN')
    print(json.dumps({'prepared': len(targets), 'root': str(out), 'model_requests': 0}))


def check(out):
    for relative, expected in read(out/'execution-lock.json')['files'].items():
        path = out/relative
        assert path.resolve().is_relative_to(out.resolve()) and not path.is_symlink()
        assert sha(path) == expected, 'FROZEN_INPUT_CHANGED: '+relative
    plan = read(out/'plan.json')
    assert plan['version'] == VERSION and len(plan['targets']) == 30
    instructions = (out/'execution-root/runner/DS_BASE_PROMPT.txt').read_text()
    for row in plan['targets']:
        directory = Path(row['directory'])
        assert directory.resolve().is_relative_to(out.resolve())
        assert read(directory/'request.json') == request_body(read(directory/'input.json'), instructions)
    return plan


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never resend credentials or silently duplicate a request.


def call_once(out, task_id, secret):
    plan = read(out/'plan.json')
    row = next(x for x in plan['targets'] if x['task_id'] == task_id)
    directory = Path(row['directory'])
    assert sha(directory/'request.json') == row['request_sha256']
    marker = directory/'http-started.json'
    # Exclusive marker survives a lost response. No resume/retry sends another POST.
    with marker.open('x') as handle:
        json.dump({'at': now(), 'request_sha256': row['request_sha256'], 'attempt': 1}, handle)
    if secret.is_symlink() or not secret.is_file():
        raise ValueError('CREDENTIAL_FILE_MISSING_OR_UNSAFE')
    credential = secret.read_text().strip()
    if not credential:
        raise ValueError('EMPTY_CREDENTIAL_FILE')
    request = urllib.request.Request(ENDPOINT, data=packed(read(directory/'request.json')).encode(),
                                    headers={'Authorization': 'Bearer '+credential,
                                             'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=plan['timeout_seconds']) as stream:
            with (directory/'response.raw.json').open('xb') as output:
                while True:
                    block = stream.read(65536)
                    if not block:
                        break
                    output.write(block)
                    output.flush()
        response = read(directory/'response.raw.json')
        write(directory/'api-status.json', {'status': response.get('status'), 'response_id': response.get('id'),
              'model': response.get('model'), 'incomplete_details': response.get('incomplete_details'),
              'usage': response.get('usage'), 'at': now()})
    except urllib.error.HTTPError as error:
        (directory/'http-error.body').write_bytes(error.read())
        write(directory/'api-status.json', {'status': 'HTTP_ERROR', 'http_status': error.code, 'at': now(), 'usage': None})
    except (urllib.error.URLError, OSError, ValueError) as error:
        write(directory/'api-status.json', {'status': 'NETWORK_OR_RESPONSE_ERROR', 'error_type': type(error).__name__,
                                           'at': now(), 'usage': None})


def journal(out, row, state, detail=None):
    key = ':'.join((GROUP, row['task_id'], METHOD))
    with MUTEX, sqlite3.connect(out/'ledger.sqlite3') as db:
        if state == 'DETECT_RUNNING':
            db.execute('UPDATE targets SET state=?,starts=starts+1,detail=? WHERE key=? AND starts=0',
                       (state, json.dumps(detail), key))
            assert db.total_changes == 1, 'DUPLICATE_DISPATCH'
        else:
            db.execute('UPDATE targets SET state=?,detail=? WHERE key=?', (state, json.dumps(detail), key))


def run_one(out, row, secret):
    directory = Path(row['directory'])
    detail = {'started': now(), 'attempt': 1}
    journal(out, row, 'DETECT_RUNNING', detail)
    state, error = 'FAILED', None
    try:
        command = [sys.executable, '-I', str(out/'execution-root/runner/ds_base.py'),
                   'request', '--out', str(out), '--task', row['task_id'], '--secret', str(secret)]
        with (directory/'request-process.log').open('xb') as log:
            completed = subprocess.run(command, stdout=log, stderr=log, timeout=2700, check=False)
        if completed.returncode:
            raise ValueError('REQUEST_PROCESS_FAILED')
        status = read(directory/'api-status.json')
        if status['status'] != 'completed':
            raise ValueError('PROVIDER_'+str(status['status']).upper())
        value = read(directory/'response.raw.json')
        packet = read(directory/'input.json')
        text = response_text(value)
        (directory/'final-response.txt').write_text(text)
        ids = validate_response(value, {x['id'] for x in packet['candidates']})
        result = {'schema': 'ds-base-result-v1', 'task_id': row['task_id'], 'base_sha': row['base_sha'],
                  'testcases': ids, 'plan_sha256': sha(out/'plan.json'),
                  'request_sha256': row['request_sha256'], 'response_sha256': sha(directory/'response.raw.json'),
                  'final_answer_sha256': sha(directory/'final-response.txt'), 'response_id': value.get('id'),
                  'returned_model': value.get('model'), 'at': now()}
        write(directory/'sealed-result.json', {**result, 'seal': canonical(result)})
        state = 'DETECT_SEALED'
    except subprocess.TimeoutExpired:
        error = 'WALL_TIMEOUT'
    except (OSError, ValueError, KeyError, TypeError) as exception:
        # Exception text is generated locally; never serialize request headers.
        error = str(exception) if isinstance(exception, ValueError) else type(exception).__name__
    detail.update(ended=now(), error=error)
    write(directory/'outcome.json', {'state': state, **detail})
    journal(out, row, state, detail)
    print(json.dumps({'pr': row['pr'], 'state': state, 'error': error}), flush=True)


def metrics(ids, gold):
    ids, gold = set(ids), set(gold)
    tp, fp, fn = len(ids & gold), len(ids-gold), len(gold-ids)
    p, r = tp/len(ids) if ids else 0, tp/len(gold) if gold else 0
    return {'tp': tp, 'fp': fp, 'fn': fn, 'precision': p, 'recall': r,
            'f1': 2*p*r/(p+r) if p+r else 0}


def summarize(rows):
    positive = [x['metrics'] for x in rows if x['gold_count']]
    totals = {k: sum(x['metrics'][k] for x in rows) for k in ('tp', 'fp', 'fn')}
    tp, fp, fn = (totals[k] for k in ('tp', 'fp', 'fn'))
    return {'tasks': len(rows), 'positive_tasks': len(positive), **totals,
            'macro': {k: sum(x[k] for x in positive)/len(positive) for k in ('precision', 'recall', 'f1')},
            'micro': {'precision': tp/(tp+fp) if tp+fp else 0, 'recall': tp/(tp+fn) if tp+fn else 0,
                      'f1': 2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else 0}}


def evaluate(out):
    plan = check(out)
    with sqlite3.connect(out/'ledger.sqlite3') as db:
        states = dict(db.execute('SELECT key,state FROM targets'))
    assert len(states) == 30 and all(x in ('DETECT_SEALED', 'FAILED') for x in states.values())
    stage(out, 'ALL_TERMINAL_SCORING_ON_HOST')
    # First label access in this pipeline, after all 30 predictions are terminal.
    reference_path = ARTIFACTS/'b2-experiment-20261120-v1/host-comparison/metrics-B2.json'
    reference = read(reference_path)['tasks']
    rows, retrieval, usage = [], [], []
    for row in plan['targets']:
        directory = Path(row['directory'])
        state = states[':'.join((GROUP, row['task_id'], METHOD))]
        task = reference[row['task_id']]
        assert task['base_sha'] == row['base_sha']
        gold, ids = task['labels']['testcases'], []
        if state == 'DETECT_SEALED':
            result = read(directory/'sealed-result.json')
            seal = result.pop('seal')
            assert canonical(result) == seal and result['plan_sha256'] == sha(out/'plan.json')
            assert result['response_sha256'] == sha(directory/'response.raw.json')
            ids = validate_response(read(directory/'response.raw.json'),
                                    {x['id'] for x in read(directory/'input.json')['candidates']})
            assert ids == result['testcases']
        record = {'task_id': row['task_id'], 'pr': row['pr'], 'state': state, 'testcases': ids,
                  'gold_count': len(gold), 'metrics': metrics(ids, gold)}
        rows.append(record)
        pool = [x['id'] for x in read(directory/'input.json')['candidates']]
        retrieval.append({**record, 'testcases': pool, 'metrics': metrics(pool, gold)})
        status = read(directory/'api-status.json') if (directory/'api-status.json').exists() else {}
        usage.append({'task_id': row['task_id'], 'status': status.get('status', 'NO_RESPONSE'),
                      'usage': status.get('usage'), 'response_id': status.get('response_id'),
                      'returned_model': status.get('model'), 'incomplete_details': status.get('incomplete_details')})
    historical = {}
    for name, path in [('baseline', BASELINE/'host-comparison/results-baseline.json'),
                       ('B2baseline', ARTIFACTS/'b2baseline-20261121-v2/host-comparison/results-B2baseline.json'),
                       ('B2', ARTIFACTS/'b2-experiment-20261120-v1/host-comparison/results-B2.json')]:
        value = read(path)
        historical[name] = {'path': str(path), 'sha256': sha(path),
                            'summary': value.get('baseline') or value.get('native') or
                            {k: value['B2'][k] for k in ('methods', 'all_task_counts', 'macro')}}
    report = {'schema': 'ds-base-evaluation-v1', 'at': now(), 'ds-base': summarize(rows),
              'retrieval_top200': summarize(retrieval), 'rows': rows, 'retrieval_rows': retrieval,
              'token_records': usage, 'historical': historical, 'labels_source_sha256': sha(reference_path),
              'comparison': 'Historical sequential controls; single API budget differs from native multi-turn rollout.'}
    write(out/'host-comparison/results-ds-base.json', report)
    summary = report['ds-base']
    text = ['# ds-base 最终结果', '', '30 PR；原始源码 BM25 Top-200 + DeepSeek Flash/high 单次筛选。', '',
            f"成功 {sum(x['state']=='DETECT_SEALED' for x in rows)}，失败 {sum(x['state']=='FAILED' for x in rows)}。", '',
            '|指标|宏平均|微平均|', '|---|---:|---:|']
    for key in ('precision', 'recall', 'f1'):
        text.append(f"|{key}|{summary['macro'][key]:.2%}|{summary['micro'][key]:.2%}|")
    text += ['', f"TP={summary['tp']}，FP={summary['fp']}，FN={summary['fn']}。", '',
             '失败保留在分母；无目标 PR8067 不计宏平均，其误报计入微平均。',
             '缺失 usage 不补零；输出 token 已包含推理，不重复累加。', '',
             '详见 host-comparison/results-ds-base.json；此报告在全部任务终态后生成。']
    (out/'DS_BASE_RESULTS.md').write_text('\n'.join(text)+'\n')
    write(out/'completion.json', {'status': 'COMPLETE', 'targets': 30, 'at': now(),
                                 'results_sha256': sha(out/'host-comparison/results-ds-base.json')})
    stage(out, 'COMPLETE')


def workflow(out, secret):
    with (out/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = check(out)
        assert read(out/'authorization.json')['plan_sha256'] == sha(out/'plan.json')
        assert secret.is_file() and not secret.is_symlink(), 'Credential file unavailable'
        if (out/'ledger.sqlite3').exists():
            raise ValueError('Existing journal: automatic resume/retry is prohibited')
        with sqlite3.connect(out/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets (key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
            db.executemany('INSERT INTO targets VALUES (?,?,0,NULL)',
                           [(':'.join((GROUP, r['task_id'], METHOD)), 'PENDING') for r in plan['targets']])
        stat = Path(f'/proc/{os.getpid()}/stat').read_text().split(') ', 1)[1].split()
        write(out/'workflow-process.json', {'pid': os.getpid(), 'start_ticks': stat[19], 'at': now()})
        stage(out, 'RUNNING_AUTHORIZED_DS_BASE')
        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(run_one, out, row, secret) for row in plan['targets']]
                for future in as_completed(futures):
                    future.result()
            evaluate(out)
        except Exception:
            stage(out, 'STOPPED_INSPECT_REQUIRED')
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('prepare', 'check', 'run', 'request', 'evaluate'))
    parser.add_argument('--out', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--task')
    parser.add_argument('--secret', type=Path, default=Path.home()/'.config/sdd-bench/deepseek-api-key')
    args = parser.parse_args()
    out = args.out.resolve()
    if args.command == 'prepare':
        prepare(out)
    elif args.command == 'check':
        check(out)
        print('PASS: frozen inputs and exact request whitelist')
    elif args.command == 'run':
        workflow(out, args.secret)
    elif args.command == 'request':
        call_once(out, args.task, args.secret)
    else:
        evaluate(out)


if __name__ == '__main__':
    main()
