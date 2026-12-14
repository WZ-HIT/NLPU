"""Exercise G in the actual readonly sandbox, without credentials or models."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile


def inside(method, planning):
    sys.dont_write_bytecode = True
    sys.path.insert(0, '/run/sdd-public')
    from probe import probe
    import iteration
    result = probe(method, planning)
    assert result['pass'], result
    assert not Path('/run/secrets/deepseek-api-key').exists()
    assert not Path('/workspace/test-traces').exists()
    root = Path('/workspace/test-intentions')
    sys.path.insert(0, str(root))
    main = runpy.run_path(str(root/'read.py'))['main']
    manifest = json.loads((root/'manifest.json').read_text())
    assert manifest['representation_format'] == 'g-menu-iteration-v1'
    assert manifest['material_group'] == 'G2'
    import g_search
    assert manifest['search_contract']['ranking_version'] == g_search.VERSION
    assert manifest['search_contract']['weights'] == g_search.WEIGHTS
    with sqlite3.connect((root/'.dynamic.sqlite3').as_uri()+'?mode=ro&immutable=1', uri=True) as db:
        row = db.execute("SELECT id FROM methods WHERE status='complete' AND id IN "
                         "(SELECT test_id FROM coverage) ORDER BY id LIMIT 1").fetchone()
    if row:
        identity = row[0]
    else:
        with sqlite3.connect((root/'.ti.sqlite3').as_uri()+'?mode=ro&immutable=1', uri=True) as db:
            identity = db.execute('SELECT id FROM tests ORDER BY id LIMIT 1').fetchone()[0]

    def call(argv):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = main(argv, root=root)
        assert code == 0, stream.getvalue()
        return json.loads(stream.getvalue())

    assert manifest['search_default'] == 20
    default = call(['search', '--query', 'test', '--search-field', 'identity'])
    explicit = call(['search', '--query', 'test', '--search-field', 'identity', '--limit', '100'])
    assert len(default['items']) == min(20, default['total'])
    assert default['items'] == explicit['items'][:20]
    assert default['total'] == explicit['total']
    menu = call(['menu', identity])
    assert set(menu) == {'test', 'test intention', 'shared', 'call tree'}
    assert 'root_depth' not in menu['call tree']
    assert menu['call tree']['depth'] == 2
    intention = menu['test intention']
    assert intention['read'] == 'match TEST_ID --ref /FIELD_PATH'
    assert len(intention['page1']) == 10 and len(intention['page2']) == 12
    record = {**call(['show', identity]), **call(['show', identity, '--page', '2'])}
    for field in intention['page1']+intention['page2']:
        expected = record
        for part in field.split('.'):
            expected = expected[part]
        assert call(['match', identity, '--ref', '/'+field.replace('.', '/')])['value'] == expected
    assert call(['tree', identity])['test_id'] == identity
    search = call(['search', '--query', identity, '--search-field', 'identity', '--limit', '1'])
    assert search['items'][0]['identity'] == identity
    import static_reader
    with static_reader.connect(root) as db:
        original = static_reader.search(db, [identity], selected=['identity'])[0]
    assert abs(search['items'][0]['score'] - original['score'] * 7/8) < 1e-7
    with tempfile.TemporaryDirectory(prefix='.g-neutral-probe-', dir=planning) as directory:
        context = iteration.make_context(root, 'neutral-probe', method, 'neutral-session',
                                         'neutral-workspace', 'neutral-task')
        iteration.initialize(directory, context)
        first = iteration.commit(directory, root, {'round': 1, 'seeds': [identity],
            'upsert': [{'id': identity, 'state': 'selected', 'reason': 'Neutral plumbing probe, not a prediction'}],
            'more_leads': True, 'converged': False})
        neighbors = call(['neighbors', '--directory', directory, '--limit', '1'])
        if neighbors['items']:
            neighbor = neighbors['items'][0]['identity']
            assert call(['shared', identity, '--with', neighbor, '--directory', directory, '--limit', '1'])['items']
        # Explicit budget recognition and the last committed snapshot, with pending leads.
        log = Path(directory)/'neutral-agent.jsonl'
        log.write_text('{"type":"turn.failed","error":{"message":"shared rollout token budget exhausted"}}\n')
        assert iteration.budget_exhausted(log)
        _, saved, reference = iteration.load(directory, root, context, recovery=True)
        assert reference['sha256'] == first['snapshot'] and not saved['state']['converged']
        iteration.commit(directory, root, {'round': 2,
            'upsert': [{'id': identity, 'state': 'excluded', 'reason': 'Neutral withdrawal'}],
            'more_leads': False, 'converged': True})
        assert iteration.finalize(directory, root)['status'] == 'NORMAL'
        assert json.loads((Path(directory)/'detection-draft.json').read_text()) == {'candidates': []}
    assert not (root/'__pycache__').exists()
    try:
        (root/'forbidden-write').write_text('forbidden')
    except OSError:
        pass
    else:
        raise AssertionError('G material writable')
    result.update(group='G2', search_default=20, pass_menu=True, field_reads=22, tree_depth=2,
                  iteration_roundtrip=True, budget_snapshot_roundtrip=True,
                  calibrated_weights=True, identity_score_ratio='7/8',
                  readonly=True, network='none', model_requests=0, model_credentials=False)
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--inside', action='store_true')
    parser.add_argument('--group')
    parser.add_argument('--method', required=True)
    parser.add_argument('--planning', required=True)
    args = parser.parse_args()
    inside(args.method, args.planning)
