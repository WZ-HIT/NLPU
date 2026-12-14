"""Frozen B cards and evidence with Scrapy-held-out fitted text weights."""
import ast
import json
from pathlib import Path
import shutil
from . import first30
from .stage_b_bundle import checked

BASE = Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PARENT = BASE / 'b0-b1-experiment-20261120-v1'
FIT = BASE / 'offline-text-fit-20261120-v1'
OUTPUT = BASE / 'b2-materials-20261120-v1'
FIELDS = ('identity', 'path', 'owner', 'dependencies', 'facts.assertions',
          'facts.assignments', 'facts.calls', 'facts.conditions', 'facts.mock', 'facts.parameters')


def fitted_weights():
    review = json.loads((FIT / 'independent-review.json').read_text())
    assert review['status'] == 'PASS' and review['dynamic_inputs'] == 0
    path = FIT / 'fitted-weights.json'
    assert first30.sha(path) == review['fitted_weights_sha256']
    weights = json.loads(path.read_text())['learned_by_held_repository']['scrapy/scrapy']
    assert set(weights) == set(FIELDS) and all(type(w) in (int, float) and w >= 0 for w in weights.values())
    assert abs(sum(weights.values()) - 10) < 1e-10
    model = json.loads((FIT / 'models/static-scrapy__scrapy.json').read_text())
    completed = json.loads((FIT / 'completion.json').read_text())
    assert completed['status'] == 'COMPLETE'
    assert first30.sha(FIT / 'static-results.json') == completed['artifacts']['static-results.json']
    assert json.loads((FIT / 'static-results.json').read_text())['models']['scrapy/scrapy'] == model
    tasks = {t['task_id']: t for t in json.loads((FIT / 'plan.json').read_text())['tasks']}
    assert all(tasks[t]['repo'] != 'scrapy/scrapy' for t in model['fit_tasks'] + model['validation_tasks'])
    assert model['weights'] == [weights[f] for f in FIELDS]
    return weights


def weighted_source(source, weights):
    tree = ast.parse(source)
    assignment = next(n for n in tree.body if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == 'WEIGHTS' for t in n.targets))
    original = ast.literal_eval(assignment.value)
    updated = {**original, **weights}
    lines = source.splitlines(keepends=True)
    result = ''.join(lines[:assignment.lineno - 1]) + 'WEIGHTS = ' + repr(updated) + '\nPREVIEW_WEIGHTS = ' + repr(original) + '\n' + ''.join(lines[assignment.end_lineno:])
    marker = "-WEIGHTS.get(h[0]['field'], 1)"
    assert result.count(marker) == 1
    result = result.replace(marker, "-PREVIEW_WEIGHTS.get(h[0]['field'], 1)")
    return result, original, updated


def publish(output=OUTPUT):
    output = Path(output)
    if output.exists():
        raise ValueError('Use a fresh B2 publication')
    weights = fitted_weights()
    plan = json.loads((PARENT / 'plan.json').read_text())
    bases = sorted({r['base_sha'] for r in plan['targets'] if r['group'] == 'B0'})
    assert len(bases) == 22
    records = {}
    for base in bases:
        source = PARENT / 'execution-root/experiment-artifacts/b01/B0' / base
        manifest = checked(source)
        assert manifest['material_group'] == 'B' and manifest['representation_format'] == 'matched-intention-v1'
        target = output / 'materials/B2' / base
        shutil.copytree(source, target)
        text, original, new = weighted_source((target / 'search_view.py').read_text(), weights)
        (target / 'search_view.py').write_text(text)
        contract = json.loads((target / 'field-contract.json').read_text())
        assert contract['weights'] == original
        contract.update(weights=new, preview_weights=original)
        (target / 'field-contract.json').write_text(json.dumps(contract, ensure_ascii=False, indent=2) + '\n')
        updated = {**manifest, 'search_weight_version': 'text-fit-scrapy-held-out-v1'}
        updated['files'] = {**manifest['files'], **{name: first30.sha(target / name) for name in ('search_view.py', 'field-contract.json')}}
        (target / 'manifest.json').write_text(json.dumps(updated, ensure_ascii=False, indent=2) + '\n')
        checked(target)
        for name, digest in manifest['files'].items():
            if name not in ('search_view.py', 'field-contract.json'):
                assert first30.sha(target / name) == digest
        records[base] = {'sha256': first30.sha(target / 'manifest.json'), 'tests': manifest['test_count'],
                         'parent_sha256': first30.sha(source / 'manifest.json')}
        print(json.dumps({'B2_materials_done': len(records), 'expected': 22, 'model_calls': 0}), flush=True)
    result = {'status': 'PASS', 'base_count': 22, 'groups': ['B2'], 'artifacts': records,
              'weights': weights, 'weight_profile': 'Scrapy held out; fit/validation only Ansible, Matplotlib and pandas',
              'fit_weights_sha256': first30.sha(FIT / 'fitted-weights.json'),
              'fit_model_sha256': first30.sha(FIT / 'models/static-scrapy__scrapy.json'),
              'changed_files': ['search_view.py', 'field-contract.json', 'manifest.json'],
              'snippet_priority_unchanged': True, 'dynamic_relations': False, 'model_calls': 0}
    (output / 'acceptance.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    return result


if __name__ == '__main__':
    publish()
