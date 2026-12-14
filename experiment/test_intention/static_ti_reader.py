"""Standalone reader for both static-TI reading modes. Python stdlib only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

if __package__:
    from . import search_view as search_engine
else:
    import search_engine

SEARCH_VERSION = 'static-ti-bc-bm25-v1'
FIRST = ('identity', 'path', 'owner', 'dependencies', 'facts')
FIELDS = ('identity', 'path', 'owner', 'dependencies',
          'facts.calls', 'facts.assignments', 'facts.assertions', 'facts.conditions', 'facts.mock', 'facts.parameters',
          'inputs', 'operations', 'environment_mock', 'maintenance.annotations', 'maintenance.inheritance',
          'maintenance.context_calls', 'maintenance.imports', 'maintenance.guards')
# The unchanged B/C table: fields absent from it, including the three new static
# views, receive the original engine's default weight of 1.
WEIGHTS = search_engine.WEIGHTS


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def connect(root):
    return sqlite3.connect((root / '.ti.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1', uri=True)


def split(record, number):
    return {k: v for k, v in record.items() if (k in FIRST) == (number == 1)}


def load(db, identity):
    row = db.execute('SELECT record FROM tests WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('Unknown source test ID')
    return json.loads(row[0])


def searchable(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, list):
        return [text for item in value for text in searchable(item)]
    if isinstance(value, dict):
        ignored = {'id', 'source', 'scope', 'origin_scope', 'controls', 'status', 'basis', 'reason',
                   'runtime_value_evaluated', 'order_basis', 'file_sha256', 'source_sha256',
                   'line', 'related_assignment_lines', 'call_id', 'call_source', 'depth', 'origin'}
        return [text for key, item in value.items() if key not in ignored for text in searchable(item)]
    return []


def units(record):
    for field in FIELDS:
        parts = field.split('.')
        value = record[parts[0]]
        if len(parts) == 2:
            value = value[parts[1]]
        for i, item in enumerate(value if isinstance(value, list) else [value]):
            ref = '/'+'/'.join(parts)+(('/'+str(i)) if isinstance(value, list) else '')
            src = (item.get('call_source') or item.get('source')) if isinstance(item, dict) else None
            # Calls, mock records and operations from the same syntax share a score group.
            if isinstance(src, dict):
                key = encoded([src['path'], src['start_line'], src.get('start_column')])
            elif isinstance(item, dict) and 'line' in item:
                key = encoded([record['path'], item['line'], None])
            else:
                key = ref
            text = ' '.join(searchable(item))
            if text:
                yield field, ref, key, text
            if field == 'inputs' and isinstance(item, dict):
                origin = item.get('origin')
                origin_ref = ref+'/origin'
                while isinstance(origin, dict) and isinstance(origin.get('source'), dict):
                    src = origin['source']
                    key = encoded([src['path'],src['start_line'],src.get('start_column')])
                    yield field, origin_ref, key, origin.get('expression','')
                    origin = origin.get('upstream')
                    origin_ref += '/upstream'


def search_documents(db, with_vectors=True):
    documents = {identity: {'id': identity, 'path': path, 'fields': []}
                 for identity, path in db.execute('SELECT id,path FROM tests ORDER BY id')}
    for identity, field, ref, evidence, text in db.execute('SELECT test_id,field,ref,evidence,text FROM search'):
        documents[identity]['fields'].append({'field': field, 'ref': ref, 'evidence': evidence, 'text': text})
    if with_vectors:
        for identity, raw in db.execute('SELECT test_id,vectors FROM search_vectors'):
            documents[identity]['vectors'] = json.loads(raw)
        if any('vectors' not in doc for doc in documents.values()):
            raise ValueError('Incomplete BM25 vectors')
    return list(documents.values())


def build_search_index(db):
    """Same tokenizer, DF, field lengths and scorer as frozen B/C; no model."""
    documents = search_documents(db, with_vectors=False)
    for doc in documents:
        doc['vectors'] = search_engine.vectorize(doc['fields'])
    stats = search_engine.statistics(documents)
    # As in B/C's maintenance index, add average lengths for allowed extra fields.
    for field in FIELDS:
        stats['avg'][field] = sum(sum(doc['vectors'].get(field, {}).values())
                                  for doc in documents)/max(1, len(documents))
    db.executescript('''CREATE TABLE search_vectors(test_id TEXT PRIMARY KEY,vectors TEXT);
        CREATE TABLE search_metadata(value TEXT);''')
    db.executemany('INSERT INTO search_vectors VALUES(?,?)',
                   ((doc['id'], encoded(doc['vectors'])) for doc in documents))
    db.execute('INSERT INTO search_metadata VALUES(?)',
               (encoded({'search_version': SEARCH_VERSION, 'statistics': stats}),))
    return stats


def search(db, queries, mode='or', selected=(), file=None, sort='field-bm25-v1', *, scorer=None):
    if not queries or any(not q.strip() for q in queries):
        raise ValueError('At least one nonempty query is required')
    if any(f not in FIELDS for f in selected):
        raise ValueError('Unknown search field')
    if mode not in ('or', 'and') or sort not in search_engine.SORTS:
        raise ValueError('Invalid search mode or sort')
    metadata = json.loads(db.execute('SELECT value FROM search_metadata').fetchone()[0])
    stats = metadata['statistics']
    if metadata['search_version'] != SEARCH_VERSION or stats['version'] != search_engine.VERSION:
        raise ValueError('Unexpected search version')
    rows = []
    for doc in search_documents(db):
        if file and doc['path'] != file:
            continue
        eligible, hits = search_engine.matches(doc, queries, mode, selected)
        if not eligible:
            continue
        relevance = (scorer or search_engine.score)(doc, queries, hits, stats, sort, selected)
        matches = {}
        for hit, query in hits:
            key = (hit['field'], hit['ref'], hit['evidence'])
            row = matches.setdefault(key, {'field': hit['field'], 'ref': hit['ref'],
                                           'evidence': hit['evidence'], 'clauses': []})
            if query.casefold() not in row['clauses']:
                row['clauses'].append(query.casefold())
        rows.append({'identity': doc['id'], 'score': relevance, 'matches': list(matches.values())})
    rows.sort(key=lambda r: (-r['score'], r['identity']))
    for row in rows:
        row['score'] = round(row['score'], 8)
    return rows


def shared(root, identity, other=None):
    # Reuse the existing SQL and saved per-instance paths, never reconstruct a graph.
    if __package__:
        from . import dynamic_view as engine
    else:
        import shared_engine as engine
    if not (root/'.dynamic.sqlite3').exists():
        return {'identity': identity, 'status': 'unavailable', 'relation_unknown': True, 'items': []}
    with engine.connect(root) as db:
        info = engine.metadata(db, identity)
        if not info['provided']:
            return {'identity': identity, 'status': info['coverage_status'], 'relation_unknown': True, 'items': []}
        if other:
            if other == identity:
                raise ValueError('Shared relation requires different tests')
            target = engine.metadata(db, other)
            return {'identity': identity, 'other': other, 'status': target['coverage_status'],
                    'relation_unknown': not target['provided'], 'items': engine.witness_rows(db, identity, other)}
        # SQL and ordering are identical to dynamic_view_v2.shared_rows; semantic summaries omitted.
        rows = db.execute('''SELECT b.test_id,COUNT(*),MIN(f.tests)
            FROM coverage a JOIN coverage b ON a.function=b.function
            JOIN frequencies f ON f.function=a.function
            WHERE a.test_id=? AND b.test_id!=? AND a.depth<=2 AND b.depth<=2
            GROUP BY b.test_id ORDER BY MIN(f.tests),COUNT(*) DESC,b.test_id''', (identity, identity)).fetchall()
        return {'identity': identity, 'status': 'complete', 'relation_unknown': False,
                'items': [{'identity': target, 'shared_functions': count,
                           'rarest_function_test_count': frequency,
                           'witnesses_read': 'shared '+identity+' --with '+target}
                          for target, count, frequency in rows]}


def main(argv=None, root=None):
    sys.dont_write_bytecode = True
    root = Path(root) if root else Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('show', 'search', 'files', 'shared', 'source'))
    parser.add_argument('id', nargs='?')
    parser.add_argument('--page', type=int, choices=(1, 2), default=None)
    parser.add_argument('--file')
    parser.add_argument('--repository', type=Path, help='Source checkout; defaults to the parent of test-intentions')
    parser.add_argument('--usage-directory', type=Path, help='Optional passive metrics destination; defaults to SDD_TI_USAGE_DIRECTORY')
    parser.add_argument('--all', action='store_true')
    parser.add_argument('--query', action='append', default=[])
    parser.add_argument('--search-field', action='append', default=[])
    parser.add_argument('--mode', choices=('or', 'and'), default='or')
    parser.add_argument('--sort', choices=search_engine.SORTS, default='field-bm25-v1')
    parser.add_argument('--with', dest='other')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=20)
    args = parser.parse_args(argv)
    if args.offset < 0 or args.limit < 1:
        parser.error('Positive limit and nonnegative offset required')
    try:
        manifest = json.loads((root/'manifest.json').read_text())
        mode = manifest['reading_mode']
        with connect(root) as db:
            if args.command == 'show':
                if mode == 'paged' and (not args.id or args.all or args.file):
                    raise ValueError('Paged show requires one test ID; use search/files for navigation')
                if mode == 'full' and args.page is not None:
                    raise ValueError('Full mode does not have field pages')
                if args.id:
                    rows = [load(db, args.id)]
                elif args.file:
                    rows = [json.loads(row[0]) for row in db.execute('SELECT record FROM tests WHERE path=? ORDER BY id', (args.file,))]
                elif args.all:
                    rows = [json.loads(row[0]) for row in db.execute('SELECT record FROM tests ORDER BY id')]
                else:
                    raise ValueError('Select a test ID, --file or --all')
                for record in rows:
                    # No preview truncation or item paging inside a logical field page.
                    text = encoded(split(record, args.page or 1) if mode == 'paged' else record)
                    print(text, flush=True)
                    if mode == 'paged' and args.page == 2:
                        directory = args.usage_directory or os.environ.get('SDD_TI_USAGE_DIRECTORY')
                        try:
                            if not directory:
                                raise ValueError('metrics destination not configured')
                            if __package__:
                                from . import static_ti_usage as usage
                            else:
                                import ti_usage as usage
                            if Path(directory).resolve().is_relative_to(root.resolve()):
                                raise ValueError('metrics destination must be outside frozen material')
                            usage.observe(directory,record['identity'],manifest['base_sha'],len((text+'\n').encode()))
                        except (OSError,ValueError) as error:
                            print(encoded({'metric':'ti_page2_usage','status':'UNRECORDED','reason':str(error)}),file=sys.stderr)
                return 0
            if args.command == 'files':
                result = [{'path': path, 'tests': count} for path, count in db.execute('SELECT path,COUNT(*) FROM tests GROUP BY path ORDER BY path')]
            elif args.command == 'search':
                result = search(db, args.query, args.mode, args.search_field, args.file, args.sort)
            elif args.command == 'shared':
                load(db, args.id)
                if args.other:
                    load(db, args.other)
                value = shared(root, args.id, args.other)
                result = value.pop('items')
            else:
                record = load(db, args.id)
                value = record['location']; relative = Path(value['path'])
                repository = (args.repository or root.parent).resolve()
                target = repository/relative
                if relative.is_absolute() or '..' in relative.parts or target.is_symlink() or not target.resolve().is_relative_to(repository.resolve()):
                    raise ValueError('Unsafe source path')
                expected = manifest['source_files'][relative.as_posix()]
                if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                    raise ValueError('Base source changed')
                import tokenize
                with tokenize.open(target) as stream:
                    lines = stream.read().splitlines()
                result = [{'line': n+1, 'source': lines[n]} for n in range(value['start_line']-1, value['end_line'])]
            # Search and shared navigation are identical across modes, not the treatment variable.
            total = len(result)
            items = result[args.offset:args.offset+args.limit]
            end = args.offset+len(items)
            page = {'items': items, 'total': total, 'next_offset': end if end < total else None}
            if args.command == 'shared':
                page.update(value)
            print(encoded(page))
        return 0
    except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
        print(encoded({'error': type(exc).__name__, 'message': str(exc)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
