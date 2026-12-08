"""Publish paired static TI modes offline, reusing existing shallow coverage only."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from . import dynamic_view
from .static import write
from .static_ti import Extractor, FACTS, FIRST, MAINTENANCE, VERSION
from . import static_ti_reader as reader, static_ti_usage

FORMAT = 'static-ti-reading-v1'


def read_bytes(path):
    # Large archived artifacts live on a filesystem where atime journal writes can stall.
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOATIME', 0))
    except PermissionError:
        descriptor = os.open(path, os.O_RDONLY)
    with os.fdopen(descriptor, 'rb') as stream:
        return stream.read()


def sha(path):
    return hashlib.sha256(read_bytes(path)).hexdigest()


def validate(root):
    if root.is_symlink() or any(p.is_symlink() for p in root.rglob('*')):
        raise ValueError('Unsafe material path')
    manifest = json.loads(read_bytes(root/'manifest.json'))
    actual = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p != root/'manifest.json'}
    if actual != set(manifest['files']):
        raise ValueError('Bundle file inventory changed')
    for name, checksum in manifest['files'].items():
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts or sha(root/relative) != checksum:
            raise ValueError('Bundle changed: '+name)
    return manifest


def shared_projection(source, destination, base_sha, source_files, identities):
    parent = json.loads(read_bytes(source/'manifest.json'))
    if parent['base_sha'] != base_sha or parent.get('source_files') != source_files:
        raise ValueError('Existing dynamic material does not match the current base sources')
    old_path = source/'.dynamic.sqlite3'
    if old_path.is_symlink() or sha(old_path) != parent['files'].get('.dynamic.sqlite3'):
        raise ValueError('Existing dynamic database changed')
    with dynamic_view.connect(source) as old:
        old_ids = {r[0] for r in old.execute('SELECT id FROM methods')}
        if old_ids != set(identities):
            raise ValueError('Existing dynamic and static test inventories differ')
        with sqlite3.connect(destination) as new:
            new.executescript('''
                CREATE TABLE methods(id TEXT PRIMARY KEY,status TEXT,expected INTEGER,valid INTEGER,
                                     production_count INTEGER,shallow_count INTEGER,graph TEXT);
                CREATE TABLE coverage(test_id TEXT,function TEXT,depth INTEGER,path TEXT,
                                      PRIMARY KEY(test_id,function));
                CREATE INDEX coverage_function ON coverage(function,depth,test_id);
                CREATE TABLE frequencies(function TEXT PRIMARY KEY,tests INTEGER);
            ''')
            statuses = Counter()
            for identity, status, expected, valid in old.execute('SELECT id,status,expected,valid FROM methods ORDER BY id'):
                statuses[status] += 1
                new.execute('INSERT INTO methods VALUES(?,?,?,?,NULL,NULL,NULL)', (identity,status,expected,valid))
            rows = old.execute('''SELECT c.test_id,c.function,c.depth,c.path FROM coverage c
                JOIN methods m ON m.id=c.test_id WHERE m.status='complete' AND c.depth<=2
                ORDER BY c.test_id,c.function''').fetchall()
            for identity, function, depth, path in rows:
                witness = json.loads(path)
                if (depth not in (1, 2) or witness['nodes'][0] != identity or witness['nodes'][-1] != function
                        or len(witness['nodes'])-1 != depth or not witness.get('execution_id')):
                    raise ValueError('Invalid saved shallow path')
            new.executemany('INSERT INTO coverage VALUES(?,?,?,?)', rows)
            functions = {r[1] for r in rows}
            frequency = [(f,n) for f,n in old.execute('SELECT function,tests FROM frequencies ORDER BY function') if f in functions]
            if {f for f,n in frequency} != functions:
                raise ValueError('Existing frequency inventory incomplete')
            new.executemany('INSERT INTO frequencies VALUES(?,?)', frequency)
    return {'parent_manifest_sha256': sha(source/'manifest.json'),
            'parent_dynamic_database_sha256': sha(old_path), 'rows': len(rows),
            'statuses': dict(statuses), 'relation': 'same production function at root distance <=2 on both sides',
            'depth_and_paths': 'copied unchanged; no collector execution or BFS',
            'frequency': 'copied original distinct-complete-method frequency over full production coverage',
            'standalone_coverage_or_graph': False}


def guidance(mode):
    common = '''# Static test intentions

Use the PR title/body and the allowed base source to locate existing test methods
requiring edits. All tests remain searchable. There are no model-generated
summaries, scenarios, or semantic records. inputs/operations/environment_mock are
source-derived expressions with locations, bindings/candidates and unknowns.
Source order is not execution order. Associated definitions are not executed-test
evidence. Empty or missing extraction does not establish irrelevance. A shared
production function does not establish that both tests require changes.

    python3 test-intentions/read.py files
    python3 test-intentions/read.py search --query timeout
    python3 test-intentions/read.py search --query timeout --query Client --mode and
    python3 test-intentions/read.py search --query timeout --search-field inputs
    python3 test-intentions/read.py show 'TEST_ID'
    python3 test-intentions/read.py source 'TEST_ID'
    python3 test-intentions/read.py shared 'TEST_ID'
    python3 test-intentions/read.py shared 'TEST_ID' --with 'OTHER_TEST_ID'

Search examines all 18 static field families, including material outside page 1.
Hits disclose exact field/references. Ranking uses the same field-weighted BM25,
tokenizer, corpus DF, field-length normalization and exact-value bonus as B/C.
The unchanged B/C weight table gives inputs/operations/environment_mock weight 1.
Different fields contribute separately; source-evidence-key score merging is off.
Optional --sort tfidf/id is also supported. Scores are relevance, not edit probability.
files/search/shared navigation uses --offset/--limit in BOTH modes (default 20).
Follow next_offset; there is no permanent neighbor cutoff. --with exposes saved
bilateral <=2 paths, each with its own valid execution ID. Frequencies and paths
are reused from the existing base-pinned artifact. Only complete tests have shared
evidence; missing evidence is unknown. No coverage/trace commands or full graphs
are published. No D2 investigation receipt or scope audit is required.

Logical TI pages output complete field values, without the old byte/record cap.
The calling tool may still truncate its own output; do not interpret such truncation
as a complete TI. Original source remains available to verify task-to-method evidence.
No automatic selection, recursive neighbor expansion or production localization.
'''
    if mode == 'paged':
        return common+'''
## Paged TI reading

show TEST_ID defaults to page 1: identity/path/owner/dependencies and facts.calls,
assignments,assertions,conditions,mock,parameters. It returns ONLY these fields.
Use `show TEST_ID --page 2` for inputs/operations/environment_mock, all five
maintenance fields, location/evidence/uncertainties/extraction. Joining the two
objects reconstructs exactly the complete record. The field contract describes
the second page; no investigation checklist requires that it always be read.
'''
    return common+'''
## Complete TI reading

show TEST_ID returns the whole record. `show --file tests/example.py` returns all
complete TIs in that file; `show --all` returns every TI. Directly readable
`all-ti.jsonl` contains all records, and index.json maps original test files to
`ti-files/*.jsonl`. You may read any or all of this material directly. No field
pagination or per-test preview limit applies; reading all tests is allowed, not
required. These records are byte-for-byte the same canonical content as paged TI.
'''


def seal(root, base_sha, source_files, count, canonical_sha, mode, dynamic):
    manifest = {'schema_version': 1, 'representation_format': FORMAT, 'material_group': 'STATIC_TI',
                'base_sha': base_sha, 'test_count': count, 'source_files': source_files,
                'reading_mode': mode, 'canonical_content_sha256': canonical_sha,
                'extractor_version': VERSION, 'dynamic_contract': dynamic,
                'builder_files': {name: sha(Path(__file__).with_name(name)) for name in
                                  ('static_ti.py','static_ti_bundle.py','static_ti_reader.py','static_ti_usage.py',
                                   'search_view.py','static.py','maintenance_static.py')},
                'search_version': reader.SEARCH_VERSION,
                'search_contract': {'engine': reader.search_engine.VERSION, 'default_sort': 'field-bm25-v1',
                                    'engine_sha256': sha(Path(reader.search_engine.__file__)),
                                    'weights': reader.WEIGHTS, 'default_field_weight': 1,
                                    'source_evidence_score_deduplication': False,
                                    'query_matching': 'existing EF static text projection; casefold literal OR/AND',
                                    'result_navigation': 'offset/limit; default 20; no reader byte cap'},
                'page2_usage': {'enabled':mode=='paged','version':static_ti_usage.VERSION,
                                'destination_env':'SDD_TI_USAGE_DIRECTORY','delivery_gate':False},
                'base_verification': 'source hashes and test inventory match existing dynamic material'
                                     if dynamic.get('parent_manifest_sha256') else 'caller-declared snapshot; Git checked when available',
                'models_called': 0, 'tests_executed': 0,
                'files': {p.relative_to(root).as_posix(): sha(p) for p in sorted(root.rglob('*')) if p.is_file()}}
    write(root/'manifest.json', manifest)
    validate(root)
    return manifest


def build_pair(repository, base_sha, output, dynamic_source=None, max_depth=2, max_context_chars=24000):
    repository, output = Path(repository).resolve(), Path(output).absolute()
    if output.exists() or output.is_relative_to(repository):
        raise ValueError('Use a new output directory outside the analyzed repository')
    if len(base_sha) != 40 or any(c not in '0123456789abcdef' for c in base_sha):
        raise ValueError('Expected a full base SHA')
    if max_depth < 0 or max_context_chars < 0:
        raise ValueError('Extraction limits must be nonnegative')
    if (repository/'.git').exists():
        head = subprocess.check_output(['git','-C',str(repository),'rev-parse','HEAD'], text=True).strip()
        if head != base_sha or subprocess.run(['git','-C',str(repository),'diff','--quiet','HEAD','--','*.py']).returncode:
            raise ValueError('Repository HEAD or Python sources differ from requested base')
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.static-ti-build-', dir=output.parent))
    try:
        paged = temporary/'paged'; paged.mkdir()
        full = temporary/'full'
        extractor = Extractor(repository)
        source_files = {p: f['sha256'] for p,f in sorted(extractor.index.files.items())}
        identities = list(extractor.index.tests())
        digest = hashlib.sha256()
        counts = Counter(); files = {}
        (temporary/'canonical.jsonl').touch()
        with sqlite3.connect(paged/'.ti.sqlite3') as db, (temporary/'canonical.jsonl').open('w') as stream:
            db.executescript('''CREATE TABLE tests(id TEXT PRIMARY KEY,path TEXT,record TEXT);
                CREATE TABLE search(test_id TEXT,field TEXT,ref TEXT,evidence TEXT,text TEXT);
                CREATE INDEX tests_path ON tests(path);
                CREATE INDEX search_test ON search(test_id);''')
            for number, identity in enumerate(identities):
                record = extractor.describe(identity, max_depth, max_context_chars)
                line = reader.encoded(record)+'\n'
                digest.update(line.encode()); stream.write(line)
                db.execute('INSERT INTO tests VALUES(?,?,?)', (identity,record['path'],line.rstrip('\n')))
                db.executemany('INSERT INTO search VALUES(?,?,?,?,?)', ((identity,*unit) for unit in reader.units(record)))
                for key in ('inputs','operations','environment_mock'):
                    counts[key] += len(record[key])
                files.setdefault(record['path'], []).append(identity)
                if number % 250 == 0:
                    print(json.dumps({'stage': 'EXTRACTING_STATIC_TI', 'done': number+1, 'total': len(identities)}), flush=True)
            reader.build_search_index(db)
        dynamic = (shared_projection(Path(dynamic_source), paged/'.dynamic.sqlite3', base_sha, source_files, identities)
                   if dynamic_source else {'relation': 'unavailable', 'reason': 'No existing dynamic material supplied'})
        write(paged/'relations.json', {'kind': 'static direct candidates are in each TI; shared is queried separately'})
        index = {'tests': len(identities), 'files': [{'path': path, 'tests': len(ids)} for path,ids in sorted(files.items())]}
        write(paged/'index.json', index)
        write(paged/'field-contract.json', {'version': VERSION, 'fields': reader.FIELDS,
            'page_1': [f for f in reader.FIELDS if f.split('.')[0] in FIRST],
            'page_2': [f for f in reader.FIELDS if f.split('.')[0] not in FIRST],
            'metadata_page': 2, 'semantic_generation': False,
            'search': 'casefold literal clauses, OR/AND; B/C field-weighted BM25 and exact-value bonus',
            'search_version': reader.SEARCH_VERSION, 'weights': reader.WEIGHTS, 'default_field_weight': 1,
            'canonical_source': 'task-pre base only', 'd2_investigation_audit': False})
        shutil.copyfile(Path(reader.__file__), paged/'read.py')
        shutil.copyfile(Path(reader.search_engine.__file__), paged/'search_engine.py')
        shutil.copyfile(Path(static_ti_usage.__file__), paged/'ti_usage.py')
        shutil.copyfile(Path(dynamic_view.__file__), paged/'shared_engine.py')
        shutil.copytree(paged, full)
        (full/'ti-files').mkdir()
        streams = {}
        try:
            with (temporary/'canonical.jsonl').open() as stream:
                for line in stream:
                    record = json.loads(line); path = record['path']
                    filename = 'ti-files/'+hashlib.sha256(path.encode()).hexdigest()[:20]+'.jsonl'
                    if path not in streams:
                        streams[path] = (full/filename).open('w')
                    streams[path].write(line)
        finally:
            for stream in streams.values():
                stream.close()
        shutil.move(temporary/'canonical.jsonl', full/'all-ti.jsonl')
        index['files'] = [dict(item, ti_file='ti-files/'+hashlib.sha256(item['path'].encode()).hexdigest()[:20]+'.jsonl') for item in index['files']]
        write(full/'index.json', index)
        manifests = {}
        for mode, root in [('paged',paged),('full',full)]:
            (root/'README.md').write_text(guidance(mode))
            manifests[mode] = seal(root,base_sha,source_files,len(identities),digest.hexdigest(),mode,dynamic)
        result = {'base_sha': base_sha, 'tests': len(identities), 'source_files': len(source_files),
                  'canonical_content_sha256': digest.hexdigest(), 'counts': dict(counts),
                  'modes': {mode: {'path': str(output/mode),
                                   'bytes': sum((temporary/mode/name).stat().st_size for name in manifest['files'])}
                            for mode, manifest in manifests.items()},
                  'dynamic_reuse': dynamic, 'models_called': 0, 'tests_executed': 0}
        write(temporary/'build-report.json', result)
        temporary.rename(output)
        return result
    except BaseException:
        shutil.rmtree(temporary)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', type=Path, required=True)
    parser.add_argument('--base-sha', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--dynamic-material', type=Path)
    parser.add_argument('--max-depth', type=int, default=2)
    parser.add_argument('--max-context-chars', type=int, default=24000)
    args = parser.parse_args()
    result = build_pair(args.repository,args.base_sha,args.output,args.dynamic_material,args.max_depth,args.max_context_chars)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
