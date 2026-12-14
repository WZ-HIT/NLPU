"""Bounded, atomic investigation notes. No labels, model calls, or scoring changes."""
import argparse
import fcntl
import json
from pathlib import Path
import sys

if __package__:
    from . import contract
else:
    import contract

VERSION = 'candidate-decisions-v1'
MAX_RECORDS, MAX_UPDATES, MAX_BYTES = 256, 3, 2200
MAX_BATCH_TRANSPORT = 32
FIELDS = {'id', 'task_requirement', 'state', 'edit_scope', 'method_edit_reason',
          'support', 'against', 'unknowns', 'exposure'}
SCOPES = ('method_content', 'helper_only', 'test_identity_change', 'new_test', 'unknown')
STATES = ('selected', 'excluded', 'pending')
EXPOSURES = ('name_only', 'complete_result', 'source_expanded')


def issues(value, repository=None):
    errors = []
    def error(code, field):
        errors.append({'code': code, 'field': field})
    if not isinstance(value, dict) or set(value)!=FIELDS:
        return [{'code': 'DECISION_FIELDS', 'field': '$'}]
    for field, limit in (('id', 512), ('task_requirement', 240), ('method_edit_reason', 300)):
        if not isinstance(value[field], str) or not 1<=len(value[field])<=limit:
            error('DECISION_TEXT', field)
    for field, allowed in (('state', STATES), ('edit_scope', SCOPES)):
        if value[field] not in allowed:
            error('DECISION_ENUM', field)
    for field in ('support', 'against', 'unknowns'):
        entries = value[field]
        if not isinstance(entries, list) or len(entries)>3 or any(not isinstance(s,str) or not 1<=len(s)<=240 for s in entries):
            error('DECISION_LIST', field)
    exposure = value['exposure']
    if (not isinstance(exposure, dict) or set(exposure)!={'stage','refs'} or
        exposure.get('stage') not in EXPOSURES or not isinstance(exposure.get('refs'), list) or
        not exposure['refs'] or len(exposure['refs'])>3 or
        any(not isinstance(s,str) or not 1<=len(s)<=240 for s in exposure['refs'])):
        error('DECISION_EXPOSURE', 'exposure')
    if value['state']=='selected' and (value['edit_scope']!='method_content' or not value['support']):
        error('SELECTED_REQUIRES_METHOD_SUPPORT', 'state')
    if len(json.dumps(value, ensure_ascii=False, separators=(',',':')).encode())>MAX_BYTES:
        error('DECISION_SIZE', '$')
    if not errors:
        if '::' not in value['id']:
            error('DECISION_ID', 'id')
        else:
            path, symbol = value['id'].split('::',1)
            draft = {'candidates':[{'path':path,'symbols':[symbol],'reason':'investigation identity'}]}
            result = contract.validate(draft, repository, 'testcase-v1')
            errors += [{'code':e['code'], 'field':'id'} for e in result['errors']]
    return errors


def store_path(directory):
    directory = Path(directory)
    if directory.is_symlink() or any(p.is_symlink() for p in directory.parents):
        raise ValueError('SYMLINK_OUTPUT')
    path = directory/'.detect-progress/candidate-decisions.json'
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('SYMLINK_OUTPUT')
    return path


def _load_state(path):
    state = json.loads(path.read_text()) if path.exists() else {'version': VERSION, 'records': {}}
    if state.get('version') != VERSION or not isinstance(state.get('records'), dict):
        raise ValueError('DECISION_STORE_VERSION')
    return state


def _apply_in_memory(state, value):
    records = state['records']
    identity = value['id']
    prior = records.get(identity)
    if prior and prior['record'] == value:
        return {'changed': False, 'unchanged': True, 'revision': prior['revision']}
    if not prior and len(records) >= MAX_RECORDS:
        raise ValueError('DECISION_RECORD_LIMIT')
    revision = prior['revision'] + 1 if prior else 1
    if revision > MAX_UPDATES:
        raise ValueError('DECISION_UPDATE_LIMIT')
    # Retain up to three revisions for timeline diagnosis; interrupted replace preserves old state.
    history = prior.get('history', []) + [prior['record']] if prior else []
    records[identity] = {'revision': revision, 'record': value, 'history': history}
    return {'changed': True, 'unchanged': False, 'revision': revision}


def save(directory, value, repository):
    errors = issues(value, repository)
    if errors:
        return {'saved': False, 'errors': errors}
    path = store_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix('.lock')
    if lock.is_symlink():
        raise ValueError('SYMLINK_OUTPUT')
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        state = _load_state(path)
        applied = _apply_in_memory(state, value)
        if not applied['changed']:
            return {'saved': True, 'unchanged': True, 'revision': applied['revision']}
        contract.atomic_json(path, state)
        return {'saved': True, 'revision': applied['revision'], 'records': len(state['records'])}


def save_batch(directory, payload, repository):
    items = payload.get('records') if isinstance(payload, dict) and 'records' in payload else payload
    if not isinstance(items, list):
        return {'status': 'failed', 'saved': False, 'errors': [{'code': 'DECISION_BATCH_NOT_LIST', 'field': '$'}]}
    if len(items) > MAX_BATCH_TRANSPORT:
        return {
            'status': 'failed',
            'saved': False,
            'errors': [{'code': f'DECISION_BATCH_TRANSPORT_LIMIT_{MAX_BATCH_TRANSPORT}', 'field': '$'}],
        }
    path = store_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix('.lock')
    if lock.is_symlink():
        raise ValueError('SYMLINK_OUTPUT')
    with lock.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        state = _load_state(path)
        mutated = False
        saved_count = 0
        unchanged_count = 0
        failed = []
        for idx, item in enumerate(items):
            rec_id = item.get('id') if isinstance(item, dict) and isinstance(item.get('id'), str) else None
            errs = issues(item, repository)
            if errs:
                failed.append({'index': idx, 'id': rec_id, 'errors': errs})
                continue
            try:
                applied = _apply_in_memory(state, item)
            except ValueError as exc:
                failed.append({'index': idx, 'id': rec_id, 'errors': [{'code': str(exc)[:160], 'field': '$'}]})
                continue
            if applied['changed']:
                mutated = True
                saved_count += 1
            else:
                unchanged_count += 1
        if mutated:
            contract.atomic_json(path, state)
        if not failed:
            status = 'ok'
        elif (saved_count + unchanged_count) > 0:
            status = 'partial'
        else:
            status = 'failed'
        return {
            'status': status,
            'saved': len(failed) == 0,
            'saved_count': saved_count,
            'unchanged_count': unchanged_count,
            'records': len(state['records']),
            'failed': failed,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('save', 'save-batch', 'status'))
    parser.add_argument('--directory', required=True)
    parser.add_argument('--repository')
    args = parser.parse_args()
    try:
        if args.command == 'save':
            if not args.repository:
                parser.error('save requires --repository')
            payload = sys.stdin.buffer.read(MAX_BYTES + 4096)
            if len(payload) > MAX_BYTES + 4095:
                raise ValueError('DECISION_INPUT_SIZE')
            result = save(args.directory, json.loads(payload), args.repository)
        elif args.command == 'save-batch':
            if not args.repository:
                parser.error('save-batch requires --repository')
            max_batch_bytes = MAX_BYTES * MAX_BATCH_TRANSPORT + 16384
            payload = sys.stdin.buffer.read(max_batch_bytes + 1)
            if len(payload) > max_batch_bytes:
                raise ValueError('DECISION_BATCH_INPUT_SIZE')
            result = save_batch(args.directory, json.loads(payload), args.repository)
        else:
            path = store_path(args.directory)
            state = json.loads(path.read_text()) if path.exists() else {'records': {}}
            result = {
                'version': VERSION,
                'record_count': len(state['records']),
                'limits': {
                    'records': MAX_RECORDS,
                    'batch_transport': MAX_BATCH_TRANSPORT,
                    'updates_per_candidate': MAX_UPDATES,
                    'bytes_per_record': MAX_BYTES,
                },
            }
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get('saved', True) else 1
    except (OSError, ValueError) as exc:
        print(json.dumps({'saved': False, 'errors': [{'code': str(exc)[:160], 'field': '$'}]}))
        return 1


if __name__=='__main__':
    sys.exit(main())
