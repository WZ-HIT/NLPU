"""B01 Agent tool: frozen B TI, one-hop shared list, atomic submission."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.dont_write_bytecode = True
ALLOWED = {'files', 'search', 'match', 'maintenance', 'show', 'facts', 'contexts',
           'relations', 'neighbors', 'sensitive', 'point'}


def validate(value, material):
    if not isinstance(value, dict) or set(value) - {'testcases', 'reasons'} or 'testcases' not in value:
        raise ValueError('Expected {"testcases": ["path::qualified_name"], "reasons": {}}')
    ids = value['testcases']
    if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
        raise ValueError('testcases must be a list of exact test IDs')
    with sqlite3.connect((material / '.evidence.sqlite3').resolve().as_uri() + '?mode=ro', uri=True) as db:
        available = {r[0] for r in db.execute('SELECT id FROM tests')}
    missing = set(ids) - available
    if missing:
        raise ValueError('Unknown test IDs: ' + repr(sorted(missing)[:5]))
    reasons = value.get('reasons', {})
    if not isinstance(reasons, dict) or any(k not in ids or not isinstance(v, str) for k, v in reasons.items()):
        raise ValueError('reasons must map selected IDs to short strings')
    return {'testcases': sorted(set(ids)), 'reasons': reasons}


def main(argv=None, workspace=Path('/workspace'), inputs=Path('/task-input')):
    argv = list(sys.argv[1:] if argv is None else argv)
    material = workspace / 'test-intentions'
    try:
        if argv and argv[0] == 'shared':
            p = argparse.ArgumentParser()
            p.add_argument('command'); p.add_argument('--offset', type=int, default=0)
            p.add_argument('--limit', type=int, default=20)
            a = p.parse_args(argv)
            if a.offset < 0 or not 1 <= a.limit <= 100:
                raise ValueError('offset >= 0; limit between 1 and 100')
            saved = json.loads((inputs / 'shared.json').read_text())
            items = saved['items'][a.offset:a.offset + a.limit]
            end = a.offset + len(items)
            print(json.dumps({'items': items, 'total': len(saved['items']),
                              'next_offset': end if end < len(saved['items']) else None,
                              'seed_statuses': saved['seed_statuses']}, ensure_ascii=False))
            return 0
        if argv == ['submit']:
            value = validate(json.load(sys.stdin), material)
            result = workspace / 'results'
            temp = result / 'final.json.tmp'
            with temp.open('w') as f:
                json.dump(value, f, ensure_ascii=False); f.flush(); os.fsync(f.fileno())
            os.replace(temp, result / 'final.json')
            print(json.dumps({'status': 'SUBMITTED', 'testcases': len(value['testcases'])}))
            return 0
        if not argv or argv[0] not in ALLOWED:
            raise ValueError('Commands: shared, ' + ', '.join(sorted(ALLOWED)) + ', submit. Raw source is unavailable.')
        sys.path.insert(0, str(material))
        spec = importlib.util.spec_from_file_location('b01_original_reader', material / 'read.py')
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        return reader.main(argv, root=material, repository=workspace)
    except (ValueError, OSError, sqlite3.Error) as e:
        print(json.dumps({'error': str(e)[:500]}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
