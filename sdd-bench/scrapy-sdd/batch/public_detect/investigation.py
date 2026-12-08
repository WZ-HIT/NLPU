"""Gold-free v2 investigation audit. Receipts are observed; reasons are self-reported.

Run `record --directory PLAN` with JSON on stdin (task/seed/page/neighbor records).
The v2 TI reader writes query receipts with --audit-directory PLAN. `check` reports
unfinished work; this is an audit of process, never a test-selection algorithm.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import sys

VERSION = 'investigation-v2'
KINDS = ('annotation', 'naming', 'construction', 'behavior', 'mixed', 'unknown')


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def path_for(directory):
    path = Path(directory)/'.detect-progress/investigation.json'
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('UNSAFE_AUDIT_PATH')
    return path


def load(directory):
    path = path_for(directory)
    state = json.loads(path.read_text()) if path.exists() else {'version': VERSION, 'events': []}
    if state.get('version') != VERSION or not isinstance(state.get('events'), list):
        raise ValueError('AUDIT_VERSION')
    return state


def append(directory, value):
    path = path_for(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix('.lock')
    if lock.is_symlink():
        raise ValueError('UNSAFE_AUDIT_LOCK')
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        state = load(directory)
        if len(state['events']) >= 10000:
            raise ValueError('AUDIT_EVENT_LIMIT')
        event = dict(value, seq=len(state['events'])+1, time=timestamp())
        state['events'].append(event)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(descriptor, 'w') as out:
                json.dump(state, out, ensure_ascii=False, separators=(',', ':'))
                out.flush(); os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            if Path(temporary).exists():
                Path(temporary).unlink()
    return event['seq']


def observe(directory, argv, page):
    """Called by the reader only after a successful read; never accept receipt on stdin."""
    command = argv[0]
    def option(name, default=None):
        return argv[argv.index(name)+1] if name in argv else default
    identity = argv[1] if len(argv)>1 and not argv[1].startswith('-') else None
    items = page.get('items', [])
    neighbors = [r['id'] for r in items if r.get('id') and
                 ('shared_functions' in r or r.get('relation') == 'shared_production_within_depth_2')]
    query_key = [arg for i, arg in enumerate(argv) if arg != '--offset' and
                 not (i and argv[i-1] == '--offset')]
    return append(directory, {'type': 'query', 'command': command, 'id': identity,
        'argv': argv, 'query_key': query_key, 'offset': page.get('offset', 0),
        'next_offset': page.get('next_offset'), 'next_cursor': page.get('next_cursor'),
        'pair': option('--with'), 'neighbors': neighbors,
        'scope_ids': [r['id'] for r in items if command == 'scope' and r.get('id')],
        'fragment_count': sum(r.get('format') == 'json-text-fragment' for r in items),
        'page_sha256': hashlib.sha256(json.dumps(page, sort_keys=True).encode()).hexdigest(),
        'page_bytes': len(json.dumps(page, ensure_ascii=False, separators=(',', ':')).encode())})


def record(directory, value):
    if not isinstance(value, dict) or value.get('type') not in ('task', 'seed', 'page', 'neighbor'):
        raise ValueError('INVALID_AUDIT_RECORD_TYPE')
    required = {'task': {'kind', 'requirement', 'scope', 'static_reason'},
                'seed': {'id', 'trigger', 'action', 'reason'},
                'page': {'query_seq', 'action', 'reason'},
                'neighbor': {'id', 'seed', 'state', 'reason', 'refs'}}[value['type']]
    if set(value) != required | {'type'}:
        raise ValueError('AUDIT_RECORD_FIELDS')
    for field in required - {'scope', 'refs', 'query_seq'}:
        if not isinstance(value[field], str) or not value[field].strip() or len(value[field]) > 700:
            raise ValueError('AUDIT_TEXT_REQUIRED: '+field)
    if value['type'] == 'task' and (value['kind'] not in KINDS or
            not isinstance(value['scope'], list) or len(value['scope']) > 25 or
            any(not isinstance(p, str) or not p or len(p)>512 for p in value['scope'])):
        raise ValueError('AUDIT_TASK_KIND_OR_SCOPE')
    if value['type'] == 'seed' and value['action'] not in ('query', 'skip'):
        raise ValueError('AUDIT_SEED_ACTION')
    if value['type'] == 'page' and (type(value['query_seq']) is not int or
                                  value['action'] not in ('continue', 'stop')):
        raise ValueError('AUDIT_PAGE_ACTION')
    if value['type'] == 'neighbor' and (value['state'] not in ('checked', 'deferred') or
            not isinstance(value['refs'], list) or len(value['refs'])>5 or
            any(not isinstance(r, str) or not r or len(r)>512 for r in value['refs'])):
        raise ValueError('AUDIT_NEIGHBOR_STATE_OR_REFS')
    return {'saved': True, 'seq': append(directory, value)}


def check(directory, draft=None, group='D'):
    events = load(directory)['events']; errors = []
    tasks = [e for e in events if e['type'] == 'task']
    queries = [e for e in events if e['type'] == 'query']
    seeds = {e['id']: e for e in events if e['type'] == 'seed'}
    pages = {e['query_seq']: e for e in events if e['type'] == 'page'}
    neighbors = {(e['seed'], e['id']): e for e in events if e['type'] == 'neighbor'}
    if not tasks:
        errors.append('TASK_CLASSIFICATION_MISSING')
    elif tasks[-1]['kind'] in ('annotation', 'naming', 'construction', 'mixed') and not tasks[-1]['scope']:
        errors.append('STATIC_MAINTENANCE_SCOPE_MISSING')
    decisions_path = path_for(directory).with_name('candidate-decisions.json')
    if decisions_path.is_symlink():
        raise ValueError('UNSAFE_DECISIONS_PATH')
    decisions = json.loads(decisions_path.read_text()).get('records', {}) if decisions_path.exists() else {}
    final_ids = {c['path']+'::'+s for c in (draft or {}).get('candidates', []) for s in c['symbols']}
    shared = [q for q in queries if q['command'] == 'shared' and q['pair'] is None]
    required_seeds = final_ids | {q['id'] for q in shared}
    # Earlier selected/pending investigations also need an explicit query-or-skip outcome.
    required_seeds |= {i for i, d in decisions.items() if d['record']['state'] in ('selected', 'pending')}
    if group == 'D':
        for identity in sorted(required_seeds):
            seed = seeds.get(identity)
            if seed is None:
                errors.append('SEED_OUTCOME_MISSING: '+identity)
            elif seed['action'] == 'query' and not any(q['id'] == identity for q in shared):
                errors.append('SEED_QUERY_RECEIPT_MISSING: '+identity)
            elif seed['action'] == 'skip' and any(q['id'] == identity for q in shared):
                errors.append('SEED_SKIP_CONTRADICTS_QUERY: '+identity)
    checked = deferred = 0
    for query in queries:
        if query['command'] not in ('shared', 'scope') or query.get('pair'):
            continue
        if query['next_offset'] is not None:
            choice = pages.get(query['seq'])
            if choice is None:
                errors.append('PAGE_OUTCOME_MISSING: '+str(query['seq']))
            elif choice['action'] == 'continue' and not any(
                    q['seq'] > query['seq'] and q['query_key'] == query['query_key'] and
                    q['offset'] == query['next_offset'] for q in queries):
                errors.append('CONTINUATION_RECEIPT_MISSING: '+str(query['seq']))
        for identity in query['neighbors']:
            note = neighbors.get((query['id'], identity))
            if not note:
                errors.append('NEIGHBOR_OUTCOME_MISSING: '+identity)
                continue
            if note['state'] == 'checked':
                decision = decisions.get(identity, {}).get('record', {})
                if not note['refs'] or not decision or decision.get('exposure', {}).get('stage') != 'source_expanded':
                    errors.append('NEIGHBOR_METHOD_EVIDENCE_MISSING: '+identity)
                checked += 1
            else:
                if identity in final_ids:
                    errors.append('DEFERRED_NEIGHBOR_SELECTED: '+identity)
                deferred += 1
    return {'version': VERSION, 'complete': not errors, 'errors': sorted(set(errors)),
            'queries': len(queries), 'shared_pages': len(shared),
            'checked_exposures': checked, 'deferred_exposures': deferred,
            'scope_ids_seen': len({i for q in queries for i in q['scope_ids']}),
            'limits': 'Receipts record reader output; reasons and source reading are self-reported. '
                      'This is not a tamper-proof execution log or a correctness guarantee.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['record', 'check', 'status'])
    parser.add_argument('--directory', required=True)
    parser.add_argument('--draft', type=Path)
    parser.add_argument('--group', choices=['C', 'D'], default='D')
    args = parser.parse_args()
    try:
        if args.command == 'record':
            raw = sys.stdin.buffer.read(32769)
            if len(raw) > 32768:
                raise ValueError('AUDIT_INPUT_LIMIT')
            result = record(args.directory, json.loads(raw))
        else:
            result = check(args.directory, json.loads(args.draft.read_text()) if args.draft else None, args.group)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get('complete', result.get('saved', False)) else 2
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(json.dumps({'complete': False, 'error': str(exc)[:300]}))
        return 2


if __name__ == '__main__':
    sys.exit(main())
