"""Offline paired-content and reused-relation acceptance; no tests/model execution."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import statistics

from . import static_ti_bundle as bundle, static_ti_reader as reader, dynamic_view
from .static import write


def distribution(values):
    values = sorted(values)
    return {'min': values[0], 'median': statistics.median(values),
            'p90': values[min(len(values)-1,int(len(values)*.9))], 'max': values[-1], 'total': sum(values)} if values else {}


def verify(pair, output, dynamic_source=None):
    pair, output = Path(pair), Path(output)
    if output.exists():
        raise ValueError('Use a new acceptance output directory')
    paged, full = pair/'paged', pair/'full'
    pm, fm = bundle.validate(paged), bundle.validate(full)
    if pm['source_files'] != fm['source_files'] or pm['canonical_content_sha256'] != fm['canonical_content_sha256']:
        raise ValueError('Paired provenance differs')
    if (pm.get('search_version') != reader.SEARCH_VERSION or pm.get('search_contract') != fm.get('search_contract')
            or pm.get('search_version') != fm.get('search_version')):
        raise ValueError('Paired search contracts differ or use a historical search version')
    if bundle.sha(paged/'.ti.sqlite3') != bundle.sha(full/'.ti.sqlite3'):
        raise ValueError('Paired canonical/search databases differ')
    hasher = hashlib.sha256()
    sizes = {'page_1': [], 'page_2': [], 'full': []}
    counts = Counter(); unknown = Counter(); samples = []; seen = set()
    with reader.connect(paged) as db:
        for identity, text in db.execute('SELECT id,record FROM tests ORDER BY id'):
            record = json.loads(text)
            first, second = reader.split(record,1), reader.split(record,2)
            if set(first) != set(reader.FIRST) or set(first['facts']) != {'calls','assignments','assertions','conditions','mock','parameters'}:
                raise ValueError('Unexpected first-page fields')
            if set(first)&set(second) or {**first,**second} != record:
                raise ValueError('Field pages do not reconstruct the complete TI')
            hasher.update((text+'\n').encode())
            seen.add(identity)
            for name,value in [('page_1',first),('page_2',second),('full',record)]:
                sizes[name].append(len((reader.encoded(value)+'\n').encode()))
            for field in ('inputs','operations','environment_mock'):
                for fact in record[field]:
                    counts[field+'.'+fact['origin_scope']] += 1
            for fact in record['environment_mock']:
                unknown[fact['status']] += 1
            own_mock = [r for r in record['environment_mock'] if r['origin_scope']=='test_body']
            # Deterministic examples, preferring small real tests with mock and input evidence.
            if own_mock:
                samples.append((len(text),identity,record))
        search_checks = []
        with reader.connect(full) as other:
            for queries, fields in [(['timeout'],()),(['return_value'],('environment_mock',)),
                                   (['request'],('inputs',)),(['Client'],('operations',)),
                                   (['response','status'],())]:
                for mode in ('or','and'):
                    before = reader.search(db,queries,mode,fields)
                    after = reader.search(other,queries,mode,fields)
                    if before != after:
                        raise ValueError('Paired search differs')
                    search_checks.append({'query': queries,'fields': fields,'mode': mode,'matches': len(before)})
    if hasher.hexdigest() != pm['canonical_content_sha256'] or hasher.hexdigest() != bundle.sha(full/'all-ti.jsonl'):
        raise ValueError('Full JSONL differs from canonical TI')
    file_ids = set()
    with reader.connect(full) as db:
        for entry in json.loads(bundle.read_bytes(full/'index.json'))['files']:
            for line in bundle.read_bytes(full/entry['ti_file']).decode().splitlines():
                record = json.loads(line)
                if (record['path'] != entry['path'] or record['identity'] in file_ids
                        or reader.load(db,record['identity']) != record):
                    raise ValueError('Per-file TI mismatch or duplicate')
                file_ids.add(record['identity'])
    if file_ids != seen:
        raise ValueError('Per-file inventory differs')
    reused = None
    if dynamic_source:
        with dynamic_view.connect(Path(dynamic_source)) as old, dynamic_view.connect(paged) as new:
            expected = old.execute('''SELECT c.test_id,c.function,c.depth,c.path FROM coverage c
                JOIN methods m ON m.id=c.test_id WHERE m.status='complete' AND c.depth<=2
                ORDER BY c.test_id,c.function''').fetchall()
            actual = new.execute('SELECT test_id,function,depth,path FROM coverage ORDER BY test_id,function').fetchall()
            if expected != actual:
                raise ValueError('Reused shallow coverage or instance paths changed')
            functions = {r[1] for r in expected}
            expected_freq = [(f,n) for f,n in old.execute('SELECT function,tests FROM frequencies ORDER BY function') if f in functions]
            if expected_freq != new.execute('SELECT function,tests FROM frequencies ORDER BY function').fetchall():
                raise ValueError('Original full-inventory frequency changed')
            # Relations are a deterministic SQL join over the now-proven-identical operands.
            query = '''SELECT b.test_id,COUNT(*),MIN(f.tests)
                FROM coverage a JOIN coverage b ON a.function=b.function
                JOIN frequencies f ON f.function=a.function
                WHERE a.test_id=? AND b.test_id!=? AND a.depth<=2 AND b.depth<=2
                GROUP BY b.test_id ORDER BY MIN(f.tests),COUNT(*) DESC,b.test_id'''
            relation_checks = 0
            for identity in sorted(seen):
                # Skip missing/partial methods; their status is checked below.
                if dynamic_view.metadata(new,identity)['provided']:
                    if old.execute(query,(identity,identity)).fetchall() != new.execute(query,(identity,identity)).fetchall():
                        raise ValueError('Existing shared neighbors changed')
                    relation_checks += 1
            status_query = 'SELECT id,status,expected,valid FROM methods ORDER BY id'
            if old.execute(status_query).fetchall() != new.execute(status_query).fetchall():
                raise ValueError('Dynamic availability changed')
            if bundle.sha(paged/'.dynamic.sqlite3') != bundle.sha(full/'.dynamic.sqlite3'):
                raise ValueError('Paired shared evidence differs')
            reused = {'shallow_records_identical': len(actual), 'neighbor_lists_identical': relation_checks,
                      'saved_instance_paths_identical': True, 'full_inventory_frequencies_identical': True,
                      'dynamic_availability_identical': True}
    output.mkdir(parents=True)
    if samples:
        _,identity,sample = min(samples)
        write(output/'sample.page1.json',reader.split(sample,1))
        write(output/'sample.page2.json',reader.split(sample,2))
        write(output/'sample.full.json',sample)
        example = {'identity': identity,
                   'inputs': [r for r in sample['inputs'] if r['origin_scope']=='test_body'],
                   'operations': [r for r in sample['operations'] if r['origin_scope']=='test_body'],
                   'environment_mock': [r for r in sample['environment_mock'] if r['origin_scope']=='test_body']}
        write(output/'sample.new-fields.json',example)
        relation = reader.shared(paged,identity)
        write(output/'sample.shared.json',relation)
        if relation['items']:
            write(output/'sample.shared-witnesses.json',reader.shared(paged,identity,relation['items'][0]['identity']))
    report = {'status': 'PASS','base_sha':pm['base_sha'],'test_count':len(seen),
              'verification_code_sha256': bundle.sha(Path(__file__)),
              'canonical_content_sha256':hasher.hexdigest(), 'page_reconstruction_identical':True,
              'search_version':reader.SEARCH_VERSION,
              'direct_all_and_per_file_inventory_identical':True, 'search_checks':search_checks,
              'bytes':{k:distribution(v) for k,v in sizes.items()}, 'new_fact_counts':dict(counts),
              'environment_status_counts':dict(unknown), 'dynamic_reuse':reused,
              'sample':example['identity'] if samples else None,
              'models_called':0,'tests_executed':0,
              'limit':'offline content acceptance only; no paging effectiveness or token savings measured'}
    write(output/'acceptance.json',report)
    return report


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--dynamic-material',type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.pair,args.output,args.dynamic_material),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
