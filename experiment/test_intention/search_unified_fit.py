"""One four-repository text profile, for explicitly retrospective B2 use."""
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import shutil
import sys
import numpy as np
from . import search_fit as core, search_text_trial as text

OUTPUT = text.DATA / 'offline-unified-text-fit-20261120-v1'
USER_REQUEST = '四个仓库一起拟合一套统一权重，再运行 B2'


def main():
    text.ROOT = OUTPUT
    sys.addaudithook(text.audit)
    if (OUTPUT / 'plan.json').exists():
        raise ValueError('Use a fresh unified fit directory')
    tasks = text.read(text.SOURCE / 'plan.json')['tasks']
    plan = {'version': 'four-repository-unified-text-fit-v1', 'user_instruction': USER_REQUEST,
            'created_at': datetime.now(timezone.utc).isoformat(), 'tasks': tasks,
            'fields': list(core.FIELDS), 'uniform': dict.fromkeys(core.FIELDS, 1),
            'B0': dict(zip(core.FIELDS, core.B0.tolist())), 'primary_baseline': 'uniform',
            'relations_enabled': False, 'model_calls': 0, 'retrospective': True,
            'evaluation_scope': 'all-data metrics are descriptive; this is not held-out test performance',
            'fit': {'algorithm': 'coordinate_ascent', 'seed': text.SEED, 'restarts': 5, 'sweeps': 4,
                    'nonnegative': True, 'normalization': 'mean 1',
                    'objective': ['PR macro Recall@8', 'PR macro NDCG@8', 'PR macro Recall@20'],
                    'split': 'merge all four repositories; whole base groups into five folds; fold zero validation, rest fit; no held repository'},
            'source_references': {str(p): text.sha(p) for p in
                [text.SOURCE / 'plan.json', text.SOURCE / 'results.json', text.PREVIOUS / 'feature-seal.json']},
            'source_code': {str(Path(p.__file__)): text.sha(Path(p.__file__)) for p in (core, text)}}
    plan['source_code'][str(Path(__file__))] = text.sha(Path(__file__))
    text.write(OUTPUT / 'plan.json', plan)
    for path in plan['source_code']:
        target = OUTPUT / 'code' / Path(path).name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    text.progress('PREPARING_UNIFIED_TEXT_FEATURES', PRs=len(tasks))
    data, targets = text.datasets(plan)
    folds = core.grouped_split(data, 5, text.SEED)
    training = [d for d in data if folds[d['task_id']] != 0 and d['gold_count']]
    validation = [d for d in data if folds[d['task_id']] == 0 and d['gold_count']]
    assert not {(d['repo'], d['base_sha']) for d in training} & {(d['repo'], d['base_sha']) for d in validation}
    assert {d['repo'] for d in training} == {d['repo'] for d in validation} == {d['repo'] for d in data}
    text.progress('FITTING_ONE_UNIFIED_PROFILE', fit_PRs=len(training), validation_PRs=len(validation))
    model = core.fit(training, validation, text.SEED)
    model.update(fit_tasks=[d['task_id'] for d in training], validation_tasks=[d['task_id'] for d in validation],
                 fit_repositories=dict(Counter(d['repo'] for d in training)),
                 validation_repositories=dict(Counter(d['repo'] for d in validation)),
                 scope='all four repositories participate; no held repository; retrospective calibration')
    text.write(OUTPUT / 'model.json', model)
    weights = dict(zip(core.FIELDS, model['weights']))
    text.write(OUTPUT / 'weights.json', {'version': plan['version'], 'weights': weights,
               'uniform': plan['uniform'], 'B0': plan['B0'], 'relations_enabled': False,
               'retrospective': True, 'model_sha256': text.sha(OUTPUT / 'model.json')})
    rows = []
    for d in data:
        for variant, w in {'uniform': np.ones(10), 'B0': core.B0, 'learned': np.array(model['weights'])}.items():
            row = text.prediction(d, w, variant, 'unified-descriptive')
            row['split'] = 'validation' if folds[d['task_id']] == 0 else 'fit'
            text.verify_row(row, targets[d['task_id']])
            rows.append(row)
    report = {'scope': plan['evaluation_scope'], 'summary': text.aggregate(rows),
              'fit_summary': text.aggregate([r for r in rows if r['split'] == 'fit']),
              'validation_summary': text.aggregate([r for r in rows if r['split'] == 'validation']), 'rows': rows}
    text.write(OUTPUT / 'descriptive-results.json', report)
    for path, digest in {**plan['source_code'], **plan['source_references']}.items():
        assert text.sha(path) == digest
    for path in text.ACCESSES:
        text.check_path(path)
    text.write(OUTPUT / 'file-access-audit.json', {'status': 'PASS', 'dynamic_inputs': 0, 'paths': sorted(text.ACCESSES)})
    text.write(OUTPUT / 'independent-review.json', {'status': 'PASS', 'metric_rows_recomputed': len(rows),
               'weight_count': len(weights), 'repositories': sorted(model['fit_repositories']),
               'base_group_split_verified': True, 'weights_sha256': text.sha(OUTPUT / 'weights.json'),
               'model_sha256': text.sha(OUTPUT / 'model.json'), 'dynamic_inputs': 0})
    text.write(OUTPUT / 'completion.json', {'status': 'COMPLETE', 'model_calls': 0, 'retrospective': True,
               'artifacts': {name: text.sha(OUTPUT / name) for name in
                 ['plan.json', 'weights.json', 'model.json', 'descriptive-results.json', 'independent-review.json']}})
    text.progress('COMPLETE', weights=weights, fit_PRs=len(training), validation_PRs=len(validation))


if __name__ == '__main__':
    main()
