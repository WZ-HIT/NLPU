"""Fresh text-only weight fitting and historical-query replay, without relations.

Run with the previous trial's NumPy environment and BLAS threads set to one:
    python -B -m experiment.test_intention.search_text_trial
"""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import csv
import gzip
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
import types

import numpy as np
from .search_fit import FIELDS, B0, KS, features, fit, grouped_split, metric, order

DATA = Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PREVIOUS = DATA / 'offline-search-fit-20261120-v1'
SOURCE = DATA / 'weight-audit-four-repos-20261119-v1'
QUERY_RUN = DATA / 'b0-b1-experiment-20261120-v1'
ROOT = DATA / 'offline-text-fit-20261120-v1'
SEED = 20261120
ACCESSES = set()


def check_path(path):
    """Reject dynamic input even if an accidental dependency is introduced."""
    path = str(path)
    forbidden = ('/test-trace/', str(PREVIOUS / 'graphs') + '/',
                 '/graph-seal.json', '/graph-results.json', '/graph-diagnostics.json',
                 '/dynamic-trace-artifacts.json', '/.dynamic.sqlite3')
    if any(fragment in path for fragment in forbidden):
        raise RuntimeError('Text-only run attempted dynamic input: ' + path)


def audit(event, args):
    if event not in ('open', 'sqlite3.connect') or not isinstance(args[0], (str, bytes)):
        return
    path = args[0].decode() if isinstance(args[0], bytes) else args[0]
    check_path(path)
    if '/NLPU-experiments/' in path:
        ACCESSES.add(path)


def read(path):
    return json.loads(Path(path).read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def progress(stage, **fields):
    value = {'at': datetime.now(timezone.utc).isoformat(), 'stage': stage,
             'model_calls': 0, **fields}
    write(ROOT / 'progress.json', value)
    print(json.dumps(value, ensure_ascii=False), flush=True)


def setup():
    if (ROOT / 'plan.json').exists():
        raise ValueError('Use a fresh output directory for a fresh refit')
    plan = {'version': 'text-only-refit-v1', 'seed': SEED,
            'tasks': read(SOURCE / 'plan.json')['tasks'], 'fields': list(FIELDS),
            'variants': ['uniform', 'B0', 'learned'],
            'uniform': dict.fromkeys(FIELDS, 1), 'B0': dict(zip(FIELDS, B0.tolist())),
            'primary_baseline': 'uniform', 'relations_enabled': False,
            'scoring': {'k1': 1.2, 'b': .75, 'exact_bonus': 1,
                        'candidate_rule': 'original literal OR; no neighbor expansion'},
            'fitting': {'algorithm': 'coordinate_ascent', 'restarts': 5, 'sweeps': 4,
                        'weights': 'nonnegative, mean 1',
                        'objective': ['PR macro Recall@8', 'PR macro NDCG@8', 'PR macro Recall@20'],
                        'outer': 'leave one repository out',
                        'inner': 'base-group fit/validation split 4:1 in other repositories',
                        'fresh_models': True, 'reuse_old_fitted_models': False},
            'zero_target_PRs': 'retain; exclude from recall means and fitting',
            'retrospective': True, 'independent_unseen_test_claim': False,
            'replay': 'frozen historical queries, no fitting; mean within PR then across PRs; five maintenance weights fixed at 1',
            'model_calls': 0}
    references = [SOURCE / 'plan.json', SOURCE / 'results.json',
                  PREVIOUS / 'feature-seal.json',
                  QUERY_RUN / 'host-comparison/rank-audit-v2/queries.json']
    queries = read(references[-1])
    for base in sorted({q['base'] for q in queries}):
        directory = QUERY_RUN / 'execution-root/experiment-artifacts/b01/B0' / base
        references.extend(directory / name for name in ('.search.sqlite3', 'field-contract.json', 'search_view.py'))
    plan['source_references'] = {str(p): sha(p) for p in references}
    from . import search_fit
    files = [Path(__file__), Path(search_fit.__file__)]
    plan['source_code'] = {str(p): sha(p) for p in files}
    for path in files:
        destination = ROOT / 'code' / path.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    write(ROOT / 'plan.json', plan)
    write(ROOT / 'environment.json', {'python': sys.version, 'numpy': np.__version__})
    progress('PLAN_FROZEN', PRs=len(plan['tasks']), fields=len(FIELDS))
    return plan


def labels(tasks):
    references = read(SOURCE / 'results.json')['label_references']
    sources, targets = {}, {}
    for task in tasks:
        reference = references[task['task_id']]
        path = Path(reference['path'])
        if path not in sources:
            assert sha(path) == reference['sha256']
            sources[path] = ({row['task_id']: row for row in map(json.loads, path.read_text().splitlines())}
                             if path.suffix == '.jsonl' else read(path))
        value = sources[path][task['task_id']] if path.suffix == '.jsonl' else sources[path]
        assert value['base_sha'] == task['base_sha']
        targets[task['task_id']] = set(value['testcases'])
    return targets


def datasets(plan):
    seal = read(PREVIOUS / 'feature-seal.json')
    checks = 0
    for record in seal['bases']:
        directory = PREVIOUS / 'features' / record['repo'].replace('/', '__') / record['base_sha']
        for name, digest in record['files'].items():
            assert sha(directory / name) == digest
            checks += 1
    write(ROOT / 'feature-verification.json', {'status': 'PASS', 'bases': len(seal['bases']),
          'files_verified': checks, 'label_free_features_reused': True, 'graph_inputs': 0})
    targets = labels(plan['tasks'])
    frames, cached_ids = [], {}
    for task in plan['tasks']:
        directory = PREVIOUS / 'features' / task['repo'].replace('/', '__') / task['base_sha']
        if directory not in cached_ids:
            cached_ids[directory] = read(directory / 'ids.json')
        ids = cached_ids[directory]
        target = targets[task['task_id']]
        assert ids == sorted(ids) and target <= set(ids)
        with np.load(directory / (task['task_id'] + '.npz')) as arrays:
            assert arrays['x'].shape == (len(ids), len(FIELDS))
            frames.append({**task, 'ids': ids, 'x': arrays['x'], 'eligible': arrays['eligible'],
                           'gold': np.array([i in target for i in ids], dtype=bool), 'gold_count': len(target)})
    return frames, targets


def prediction(data, weights, variant, fold):
    indices = order(data['x'] @ weights, data['eligible'])
    scores = metric(indices, data['gold'], data['gold_count'])
    scores['candidate_gold'] = int(np.count_nonzero(data['gold'] & data['eligible']))
    return {'task_id': data['task_id'], 'repo': data['repo'], 'base_sha': data['base_sha'],
            'variant': variant, 'fold': fold, 'candidates': int(sum(data['eligible'])),
            'prediction': [data['ids'][i] for i in indices], **scores}


def aggregate(rows):
    output = {}
    for variant in ('uniform', 'B0', 'learned'):
        chosen = [r for r in rows if r['variant'] == variant]
        positive = [r for r in chosen if r['gold']]
        result = {'tasks': len(chosen), 'positive_tasks': len(positive), 'gold': sum(r['gold'] for r in positive)}
        for k in KS:
            for name in ('recall', 'ndcg'):
                result[name + str(k)] = float(np.mean([r[name + str(k)] for r in positive]))
            hits = sum(r['hits' + str(k)] for r in positive)
            result['hits' + str(k)] = hits
            result['micro_recall' + str(k)] = hits / result['gold']
            result['hit_rate' + str(k)] = float(np.mean([r['hits' + str(k)] > 0 for r in positive]))
            result['precision' + str(k)] = float(np.mean([r['hits' + str(k)] / r['returned' + str(k)]
                if r['returned' + str(k)] else 0 for r in positive]))
        result['candidate_ceiling'] = float(np.mean([r['candidate_gold'] / r['gold'] for r in positive]))
        output[variant] = result
    return output


def fit_all(data):
    rows, models = [], {}
    for index, held in enumerate(sorted({d['repo'] for d in data})):
        pool = [d for d in data if d['repo'] != held]
        test = [d for d in data if d['repo'] == held]
        split = grouped_split(pool, 5, SEED + index)
        training = [d for d in pool if split[d['task_id']] != 0 and d['gold_count']]
        validation = [d for d in pool if split[d['task_id']] == 0 and d['gold_count']]
        assert not {(d['repo'], d['base_sha']) for d in training} & {(d['repo'], d['base_sha']) for d in validation + test}
        progress('FIT_TEXT', held_repository=held, fit_PRs=len(training), validation_PRs=len(validation), test_PRs=len(test))
        started = datetime.now(timezone.utc).isoformat()
        model = fit(training, validation, SEED + index)
        model.update(held_repository=held, fit_tasks=[d['task_id'] for d in training],
                     validation_tasks=[d['task_id'] for d in validation], test_tasks=[d['task_id'] for d in test],
                     fresh_fit=True, started_at=started, finished_at=datetime.now(timezone.utc).isoformat())
        write(ROOT / 'models' / ('static-' + held.replace('/', '__') + '.json'), model)
        for d in test:
            for variant, w in {'uniform': np.ones(10), 'B0': B0, 'learned': np.array(model['weights'])}.items():
                rows.append(prediction(d, w, variant, held))
        models[held] = model
    result = {'summary': aggregate(rows), 'by_repository': {repo: aggregate([r for r in rows if r['repo'] == repo]) for repo in models},
              'models': models, 'rows': rows}
    write(ROOT / 'static-results.json', result)
    return result


def engine_from(path):
    engine = types.ModuleType('frozen_text_engine')
    exec(compile(path.read_text(), str(path), 'exec'), engine.__dict__)
    return engine


def replay_base(job):
    base, queries, tasks, learned, destination = job
    directory = QUERY_RUN / 'execution-root/experiment-artifacts/b01/B0' / base
    engine = engine_from(directory / 'search_view.py')
    documents, stats = engine.load_index(directory)
    ids = [d['id'] for d in documents]
    fields = read(directory / 'field-contract.json')['fields']
    assert ids == sorted(ids) and fields[:10] == list(FIELDS) and len(fields) == 15
    weights = {'uniform': np.ones(15), 'B0': np.r_[B0, np.ones(5)], 'learned': np.r_[learned, np.ones(5)]}
    targets = labels(tasks)
    taskmap = {t['task_id']: t for t in tasks}
    rows, score_checks = [], 0
    for query in queries:
        x, eligible = features(engine, documents, stats, query['query'], query['fields'], query['mode'], query['file'], fields)
        assert int(sum(eligible)) == query['matches']
        for i in np.flatnonzero(eligible)[:5]:
            _, hits = engine.matches(documents[i], query['query'], query['mode'], query['fields'])
            expected = engine.score(documents[i], query['query'], hits, stats, 'field-bm25-v1', query['fields'])
            assert abs(expected - float(x[i] @ weights['B0'])) < 1e-8 * max(1, abs(expected))
            score_checks += 1
        for taskid in sorted({s['task_id'] for s in query['sources']}):
            target = targets[taskid]
            assert target <= set(ids)
            data = {**taskmap[taskid], 'ids': ids, 'x': x, 'eligible': eligible,
                    'gold': np.array([i in target for i in ids], dtype=bool), 'gold_count': len(target)}
            for variant, w in weights.items():
                row = prediction(data, w, variant, 'scrapy/scrapy')
                row.update(query_key=query['key'], nonempty_literal=bool(sum(eligible)))
                rows.append(row)
    path = Path(destination) / (base + '.json.gz')
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, 'wt', compresslevel=1) as stream:
        json.dump(rows, stream, separators=(',', ':'))
    return {'base_sha': base, 'path': str(path), 'sha256': sha(path), 'score_checks': score_checks,
            'rows': [{k: v for k, v in row.items() if k != 'prediction'} for row in rows], 'accesses': sorted(ACCESSES)}


def replay_summary(rows):
    output = {}
    for variant in ('uniform', 'B0', 'learned'):
        groups = defaultdict(list)
        for row in rows:
            if row['variant'] == variant:
                groups[row['task_id']].append(row)
        positive = [v for v in groups.values() if v[0]['gold']]
        summary = {'tasks': len(groups), 'positive_tasks': len(positive), 'task_query_pairs': sum(map(len, groups.values()))}
        for k in KS:
            for field in ('recall', 'ndcg'):
                summary[field + str(k)] = float(np.mean([np.mean([r[field + str(k)] for r in group]) for group in positive]))
        output[variant] = summary
    return output


def replay(plan, static):
    queries = read(QUERY_RUN / 'host-comparison/rank-audit-v2/queries.json')
    grouped = defaultdict(list)
    for query in queries:
        grouped[query['base']].append(query)
    jobs = [(base, qs, [t for t in plan['tasks'] if t['base_sha'] == base],
             static['models']['scrapy/scrapy']['weights'], str(ROOT / 'actual-query-rows')) for base, qs in sorted(grouped.items())]
    rows, artifacts, checks, child_accesses = [], [], 0, set()
    with ProcessPoolExecutor(max_workers=4) as pool:
        for record in pool.map(replay_base, jobs):
            rows.extend(record.pop('rows'))
            child_accesses.update(record.pop('accesses'))
            checks += record['score_checks']
            artifacts.append(record)
            progress('TEXT_QUERY_REPLAY', completed_bases=len(artifacts), expected_bases=len(jobs))
    ACCESSES.update(child_accesses)
    result = {'summary': replay_summary(rows), 'rows': rows, 'artifacts': artifacts,
              'unique_queries': len(queries), 'score_checks': checks}
    write(ROOT / 'actual-query-results.json', result)
    return result


def verify_row(row, target):
    prediction_ids = row['prediction']
    assert len(prediction_ids) == len(set(prediction_ids)) and row['gold'] == len(target)
    for k in (8, 20, 100):
        returned = prediction_ids[:k]
        correct = [i for i, identity in enumerate(returned) if identity in target]
        assert len(correct) == row['hits' + str(k)] and len(returned) == row['returned' + str(k)]
        if target:
            recall = len(correct) / len(target)
            ndcg = sum(1 / math.log2(i + 2) for i in correct) / sum(1 / math.log2(i + 2) for i in range(min(k, len(target))))
            assert abs(row['recall' + str(k)] - recall) < 1e-12
            assert abs(row['ndcg' + str(k)] - ndcg) < 1e-12


def finish(plan, static, replayed, targets):
    count = 0
    for row in static['rows']:
        verify_row(row, targets[row['task_id']])
        count += 1
    for artifact in replayed['artifacts']:
        assert sha(artifact['path']) == artifact['sha256']
        with gzip.open(artifact['path'], 'rt') as stream:
            for row in json.load(stream):
                verify_row(row, targets[row['task_id']])
                count += 1
    # Read old text results only after fresh models and predictions are sealed.
    write(ROOT / 'prediction-seal.json', {name: sha(ROOT / name) for name in ('static-results.json', 'actual-query-results.json')})
    previous = read(PREVIOUS / 'static-results.json')
    same_weights = all(static['models'][repo]['weights'] == previous['models'][repo]['weights'] for repo in static['models'])
    old_rows = {(r['task_id'], r['variant']): r for r in previous['rows']}
    same_predictions = all(r['prediction'] == old_rows[(r['task_id'], r['variant'])]['prediction'] for r in static['rows'])
    write(ROOT / 'previous-text-comparison.json', {'same_weights': same_weights, 'same_predictions': same_predictions,
          'reason': 'previous text fitting was independent of shared expansion', 'previous_result_sha256': sha(PREVIOUS / 'static-results.json')})
    for path, digest in {**plan['source_references'], **plan['source_code']}.items():
        assert sha(path) == digest
    for path in ACCESSES:
        check_path(path)
    write(ROOT / 'file-access-audit.json', {'status': 'PASS', 'dynamic_input_accesses': 0, 'paths': sorted(ACCESSES)})
    weights = [{'held_repository': repo, 'field': field, 'uniform': 1, 'B0': plan['B0'][field], 'learned': model['weights'][i]}
               for repo, model in static['models'].items() for i, field in enumerate(FIELDS)]
    with (ROOT / 'weights.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(weights[0]))
        writer.writeheader()
        writer.writerows(weights)
    summary = {'status': 'COMPLETE', 'relations_enabled': False, 'model_calls': 0,
               'static': static['summary'], 'static_by_repository': static['by_repository'],
               'historical_queries': replayed['summary'], 'weights': weights,
               'same_as_previous_text_weights': same_weights, 'same_as_previous_text_predictions': same_predictions}
    write(ROOT / 'summary.json', summary)
    write(ROOT / 'verification.json', {'status': 'PASS', 'prediction_rows_recomputed': count,
          'freshly_fitted_models': 4, 'dynamic_inputs': 0, 'variants': plan['variants']})
    write(ROOT / 'completion.json', {'status': 'COMPLETE', 'model_calls': 0,
          'artifacts': {name: sha(ROOT / name) for name in ('summary.json', 'static-results.json', 'actual-query-results.json',
             'weights.csv', 'verification.json', 'file-access-audit.json', 'previous-text-comparison.json')}})
    progress('COMPLETE', summary_path=str(ROOT / 'summary.json'), dynamic_inputs=0, fresh_models=4)


def main():
    global ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT)
    args = parser.parse_args()
    ROOT = args.output.resolve()
    sys.addaudithook(audit)
    plan = setup()
    data, targets = datasets(plan)
    static = fit_all(data)
    replayed = replay(plan, static)
    finish(plan, static, replayed, targets)


if __name__ == '__main__':
    main()
