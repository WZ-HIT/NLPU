"""Publish a fresh E/F BM25 pair from verified existing TI; no re-extraction/models."""
import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile

from . import static_ti_bundle as bundle, static_ti_reader as reader
from .static import write


def reindex_pair(source, output):
    source, output = Path(source).resolve(), Path(output).absolute()
    if output.exists() or output.is_relative_to(source):
        raise ValueError('Use a fresh output outside the frozen source pair')
    parents = {mode:bundle.validate(source/mode) for mode in ('paged','full')}
    pm,fm = parents['paged'],parents['full']
    if (pm['reading_mode']!='paged' or fm['reading_mode']!='full'
            or pm['source_files']!=fm['source_files']
            or pm['canonical_content_sha256']!=fm['canonical_content_sha256']
            or bundle.sha(source/'paged/.ti.sqlite3')!=bundle.sha(source/'full/.ti.sqlite3')):
        raise ValueError('Source pair differs')
    for name in ('static_ti.py','static.py','maintenance_static.py'):
        if pm['builder_files'][name]!=bundle.sha(Path(bundle.__file__).with_name(name)):
            raise ValueError('Canonical extraction source changed: '+name)
    if tuple(json.loads(bundle.read_bytes(source/'paged/field-contract.json'))['fields'])!=reader.FIELDS:
        raise ValueError('Unexpected static field contract')
    output.parent.mkdir(parents=True,exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.static-ti-bm25-',dir=output.parent))
    before = {mode:bundle.sha(source/mode/'manifest.json') for mode in parents}
    try:
        # Reflink where available; otherwise copy. Never hardlink writable indexes
        # or edit any historical file in place.
        for mode in parents:
            subprocess.run(['cp','-a','--reflink=auto',str(source/mode),str(temporary/mode)],check=True)
        with sqlite3.connect(temporary/'paged/.ti.sqlite3') as db:
            db.executescript('DROP TABLE IF EXISTS search_vectors; DROP TABLE IF EXISTS search_metadata;')
            stats = reader.build_search_index(db)
        shutil.copyfile(temporary/'paged/.ti.sqlite3',temporary/'full/.ti.sqlite3')
        for mode,parent in parents.items():
            root=temporary/mode
            shutil.copyfile(reader.__file__,root/'read.py')
            shutil.copyfile(reader.search_engine.__file__,root/'search_engine.py')
            (root/'README.md').write_text(bundle.guidance(mode))
            contract=json.loads(bundle.read_bytes(root/'field-contract.json'))
            contract.update(search='casefold literal clauses, OR/AND; B/C field-weighted BM25 and exact-value bonus',
                            search_version=reader.SEARCH_VERSION,weights=reader.WEIGHTS,default_field_weight=1)
            write(root/'field-contract.json',contract)
            migration={'parent_manifest_sha256':before[mode],
                       'parent_search_version':parent.get('search_version','unversioned-source-evidence-sum'),
                       'canonical_content_unchanged':True,'canonical_extraction_builder_files':parent['builder_files'],
                       'source_path':str(source/mode),'action':'search reindex; no extraction/test/model execution'}
            write(root/'search-migration.json',migration)
            (root/'manifest.json').unlink()
            bundle.seal(root,parent['base_sha'],parent['source_files'],parent['test_count'],
                        parent['canonical_content_sha256'],mode,parent['dynamic_contract'])
            # Every old data file except the reader/index/guide/contract/manifest
            # must remain byte-identical, including full TI JSONL and shared DB.
            allowed={'.ti.sqlite3','read.py','README.md','field-contract.json'}
            for name,digest in parent['files'].items():
                if name not in allowed and bundle.sha(root/name)!=digest:
                    raise ValueError('Non-search material changed: '+name)
            if bundle.sha(source/mode/'manifest.json')!=before[mode]:
                raise ValueError('Historical source manifest changed')
        result={'status':'PUBLISHED_OFFLINE','base_sha':pm['base_sha'],'tests':pm['test_count'],
                'source':str(source),'source_manifests':before,'search_version':reader.SEARCH_VERSION,
                'canonical_content_sha256':pm['canonical_content_sha256'],'canonical_content_unchanged':True,
                'source_evidence_rows_unchanged':True,'shared_evidence_unchanged':True,
                'search_documents':stats['n'],'models_called':0,'tests_executed':0}
        write(temporary/'build-report.json',result)
        temporary.rename(output)
        return result
    except BaseException:
        shutil.rmtree(temporary)
        raise


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-pair',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(reindex_pair(args.source_pair,args.output),ensure_ascii=False),flush=True)


if __name__=='__main__':main()
