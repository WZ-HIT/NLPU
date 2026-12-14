"""Exercise repaired D2 reader and audit under the actual sandbox, with no model."""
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
    sys.dont_write_bytecode = True; sys.path.insert(0, '/run/sdd-public')
    from probe import probe
    result = probe(method, planning); assert result['pass'], result
    assert not Path('/run/secrets/deepseek-api-key').exists()
    assert not Path('/workspace/test-traces').exists()
    assert not Path('/data2/wangzuohit/NLPU-experiments/test-intention').exists()
    root = Path('/workspace/test-intentions'); sys.path.insert(0, str(root))
    main = runpy.run_path(str(root/'read.py'))['main']
    import investigation
    def call(argv):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = main(argv, root=root, repository=Path('/workspace'))
        assert code == 0, stream.getvalue()
        assert len(stream.getvalue().encode()) <= 6000
        return json.loads(stream.getvalue())
    manifest = json.loads((root/'manifest.json').read_text())
    assert manifest['representation_format'] == 'dynamic-intention-v2'
    assert manifest['material_group'] == 'D'
    with sqlite3.connect((root/'.dynamic.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
        identity = db.execute("SELECT id FROM methods WHERE status='complete' AND shallow_count>0 ORDER BY id LIMIT 1").fetchone()[0]
        assert db.execute("SELECT COUNT(*) FROM coverage c JOIN methods m ON c.test_id=m.id WHERE m.status!='complete'").fetchone()[0] == 0
    assert call(['search', '--query', identity, '--limit', '1'])['items'][0]['id'] == identity
    with tempfile.TemporaryDirectory(prefix='.d2-runtime-probe-', dir=planning) as directory:
        investigation.record(directory, {'type':'task','kind':'behavior','requirement':'Neutral offline probe',
            'scope':[], 'static_reason':'Exercise reader and audit plumbing; not a task prediction'})
        investigation.record(directory, {'type':'seed','id':identity,'trigger':'Neutral runtime probe',
            'action':'query','reason':'Check paged evidence and audit receipts'})
        def audited(argv):
            return call(['--audit-directory', directory, *argv])
        for command in ('show', 'source', 'coverage', 'trace'):
            assert audited([command, identity, '--limit', '1'])['items']
        page = audited(['shared', identity, '--limit', '1'])
        receipt = investigation.load(directory)['events'][-1]
        if page['next_offset'] is not None:
            investigation.record(directory, {'type':'page','query_seq':receipt['seq'],
                'action':'stop','reason':'Neutral one-page probe; no model investigation'})
        for item in page['items']:
            if 'shared_functions' in item:
                assert 'source_path' not in json.dumps(item)
                investigation.record(directory, {'type':'neighbor','id':item['id'],'seed':identity,
                    'state':'deferred','reason':'No task judgment in neutral runtime probe','refs':[]})
                assert audited(['shared', identity, '--with', item['id'], '--limit', '1'])['items']
        assert investigation.check(directory, {'candidates':[]}, 'D')['complete']
        assert call(['scope', '--kind', 'annotation', '--path', identity.split('::')[0], '--limit', '1'])['items']
    assert not (root/'__pycache__').exists()
    try:
        (root/'forbidden-write').write_text('bad')
    except OSError:
        pass
    else:
        raise AssertionError('D2 material writable')
    result.update(group='D2', material_family='D', version='dynamic-intention-v2', reader_checks=8,
                  audit_roundtrip=True, complete_only=True, readonly=True,
                  network='none', model_requests=0, model_credentials=False)
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--inside', action='store_true')
    parser.add_argument('--group'); parser.add_argument('--method'); parser.add_argument('--planning')
    args = parser.parse_args(); inside(args.method, args.planning)
