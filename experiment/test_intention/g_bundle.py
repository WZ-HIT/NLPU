"""Build G materials from frozen paged TI/shared and step-one trees, offline."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import os

from . import static_ti_bundle as frozen
from . import g_reader, g_search
from .static_call_graph import read_bytes,sha,write_json

FORMAT='g-menu-iteration-v1'
PUBLIC=Path(__file__).resolve().parents[2]/'sdd-bench/scrapy-sdd/batch/public_detect'

GUIDE='''# Test information menu and iteration

Use the task and these records to judge existing method-content edits. Relatedness
alone is insufficient. No original-source verification step is required. The test
intention menu lists page1 and page2 field names with one shared read template:
match TEST_ID --ref /FIELD_PATH. Replace TEST_ID with the menu's test identity and
replace dots in a field name with slashes (facts.calls -> /facts/calls). Each read
returns the complete requested field; page2 fields can be read directly as needed.
Optional whole-page reading remains available: show TEST_ID returns page1, and
--page 2 returns page2.
Empty/unknown facts are not evidence of irrelevance. Tree targets can be unknown
or ambiguous; they do not prove runtime execution or required edits.

    python3 test-intentions/read.py search --query timeout
    python3 test-intentions/read.py menu TEST_ID
    python3 test-intentions/read.py show TEST_ID [--page 2]
    python3 test-intentions/read.py tree TEST_ID
    python3 test-intentions/read.py search --query timeout --details --limit 1
    python3 test-intentions/read.py match TEST_ID --ref /facts/calls

Search defaults to 100 compact results: ID, field-weighted BM25 score, hit fields,
one snippet of at most 120 characters, and menu entry. --details gives full hit
references; --offset/--limit and next_offset preserve access to all base tests.
The menu is an index, not an automatic expansion of the three entries:
test intention, shared, and call tree. The call tree is rooted at the
current test (depth 0): direct callees are depth 1, and their callees are depth 2.
Helper functions occupy a call level too.

Use /run/sdd-public/iteration.py with --directory PLAN (the method's existing
planning directory). The host initializes task/base/session identity. One commit
validates changes and atomically saves the full state. JSON is read from stdin:

    python3 /run/sdd-public/iteration.py commit --directory PLAN < round.json

First change: {"round":1,"seeds":["TEST_ID"],"upsert":[{"id":"TEST_ID",
"state":"selected","reason":"Task requirement and corresponding TI fact"}],
"enqueue":[],"more_leads":true,"converged":false}

Select 1-5 seeds: an explicit task requirement OR a corresponding TI fact suffices.
If none qualifies, choose the most likely one. No confidence/source-reading gate.
Seeds do not automatically become predictions; upsert judgments select/exclude or
leave a method pending. Keep reasons short. Later changes omit seeds and carry
the next round number. Upsert can revise a selected method to excluded/pending.
enqueue adds candidates from the frozen pool OR a new full-library search.

The first commit freezes the COMPLETE union of seed neighbors, once. Inspect:

    python3 test-intentions/read.py neighbors --directory PLAN
    python3 test-intentions/read.py shared SEED --with NEIGHBOR --directory PLAN
    python3 /run/sdd-public/iteration.py status --directory PLAN

Neighbor pages default to 20 and return total/next_offset. Shared-function counts
are distinct across seeds; seed count is separate. Only original seeds can open
bilateral paths. New candidates cannot generate another neighbor pool. Missing
seed evidence remains unknown. The pool is available for candidate discovery;
it does not create a mandatory audit record for every displayed neighbor. The
explicit pending queue and pool_not_judged are separate counts.

Commit each completed investigation round. Set converged=true only when pending
is empty and more_leads=false (no remaining unchecked lead). Unchanged predictions
alone are not convergence. There is no fixed iteration limit; the single Agent
session keeps the existing overall token/time budget. At the native 10000-token
reminder: 检查待调查规模，及时提交已完成轮次. Do not estimate tokens from output bytes.

    python3 /run/sdd-public/iteration.py finalize --directory PLAN

Finalization writes the validated, converged snapshot's candidate draft. End
promptly and complete required SDD planning artifacts. No separate save/check
round-trip or per-neighbor audit. On explicit rollout exhaustion the HOST may
package the last valid committed snapshot, even if its pending queue is nonempty;
that is recovered partial delivery, not normal convergence or finished planning.
An interrupted/uncommitted round is never substituted. No snapshot means failure.
'''


def build(material,graphs,output):
    material,graphs,output=Path(material),Path(graphs),Path(output)
    if output.exists():
        raise ValueError('Use fresh G output')
    parent=frozen.validate(material)
    graph=json.loads(read_bytes(graphs/'manifest.json'))
    if parent['reading_mode']!='paged' or parent['search_version']!='static-ti-bc-bm25-v1':
        raise ValueError('Expected frozen BM25 paged TI')
    if graph['base_sha']!=parent['base_sha'] or graph['source_files']!=parent['source_files'] or graph['test_count']!=parent['test_count']:
        raise ValueError('Tree/TI base source or inventory mismatch')
    for name in ['test_trees.jsonl','calls.sqlite3']:
        if sha(graphs/name)!=graph['files'][name]:
            raise ValueError('Graph artifact changed')
    output.parent.mkdir(parents=True,exist_ok=True)
    temp=Path(tempfile.mkdtemp(prefix='.'+output.name+'-',dir=output.parent))
    try:
        for name in ['.ti.sqlite3','.dynamic.sqlite3','search_engine.py','shared_engine.py','ti_usage.py','index.json','relations.json']:
            if (material/name).exists():
                shutil.copyfile(material/name,temp/name)
        shutil.copyfile(Path(frozen.reader.__file__),temp/'static_reader.py')
        shutil.copyfile(Path(g_reader.__file__),temp/'read.py')
        shutil.copyfile(Path(g_search.__file__),temp/'g_search.py')
        for name in ['contract.py','draft.schema.json']:
            shutil.copyfile(PUBLIC/name,temp/name)
        shutil.copyfile(PUBLIC/'iteration.py',temp/'iteration_engine.py')
        shutil.copyfile(graphs/'test_trees.jsonl',temp/'trees.jsonl')
        with sqlite3.connect((graphs/'calls.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as old:
            offsets=list(old.execute('SELECT id,offset,length,sha256 FROM test_trees ORDER BY id'))
        with sqlite3.connect(temp/'.ti.sqlite3') as ti:
            ids=[r[0] for r in ti.execute('SELECT id FROM tests ORDER BY id')]
        if ids!=[r[0] for r in offsets]:
            raise ValueError('Tree/TI test identity mismatch')
        with sqlite3.connect(temp/'.trees.sqlite3') as db:
            db.execute('CREATE TABLE trees(id TEXT PRIMARY KEY,offset INTEGER,length INTEGER,sha256 TEXT)')
            db.executemany('INSERT INTO trees VALUES(?,?,?,?)',offsets)
        (temp/'README.md').write_text(GUIDE)
        manifest={**parent,'representation_format':FORMAT,'material_group':'G','reading_mode':'paged',
                  'parent_ti_manifest_sha256':sha(material/'manifest.json'),
                  'parent_tree_manifest_sha256':sha(graphs/'manifest.json'),
                  'iteration_version':'g-iteration-v1','iteration_sha256':sha(PUBLIC/'iteration.py'),
                  'search_default':100,'neighbor_default':20,'snippet_chars':120,
                  'page2_usage':{'enabled':False},'models_called':0,'tests_executed':0,
                  'files':{p.name:sha(p) for p in sorted(temp.iterdir())}}
        manifest['search_contract']={**parent['search_contract'],
                                    'ranking_version':g_search.VERSION,
                                    'weights':g_search.WEIGHTS,
                                    'default_field_weight':g_search.DEFAULT_FIELD_WEIGHT,
                                    'calibration_id':g_search.CALIBRATION_ID,
                                    'calibration_aggregation':'positive PR macro across four repositories',
                                    'result_navigation':'offset/limit; default 100; compact snippet <=120 characters'}
        write_json(temp/'manifest.json',manifest)
        frozen.validate(temp)
        for name in ['.ti.sqlite3','.dynamic.sqlite3']:
            if name in parent['files'] and sha(temp/name)!=parent['files'][name]:
                raise ValueError('Original evidence changed')
        os.replace(temp,output)
        return manifest
    except BaseException:
        shutil.rmtree(temp)
        raise


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--material',type=Path,required=True);p.add_argument('--graphs',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True);args=p.parse_args()
    value=build(args.material,args.graphs,args.output)
    print(json.dumps({'base_sha':value['base_sha'],'test_count':value['test_count'],'output':str(args.output)}))


if __name__=='__main__':main()
