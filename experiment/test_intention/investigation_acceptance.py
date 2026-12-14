"""Independent offline acceptance of v2 publications and replay. No gold/model use."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from . import dynamic_view, dynamic_view_v2, reader
from .investigation_bundle import PUBLIC
from .search_view import sha
from .stage_b_bundle import checked, write


def run(replay, previous):
    seal=json.loads((replay/'page-seal.json').read_text())
    if any(sha(replay/p)!=h for p,h in seal['files'].items()):
        raise ValueError('Replay seal changed')
    rows=json.loads((replay/'materials.json').read_text());pairs={};checks=[]
    source=Path(__file__).parent
    frozen=json.loads((previous/'plan.json').read_text())
    cfg=json.loads((previous/'execution-root'/frozen['configs']['D']).read_text())
    def invoke(root,args):
        result=subprocess.run([sys.executable,'-B',str(root/'read.py'),*args],capture_output=True,text=True,timeout=60)
        if result.returncode:
            raise ValueError(result.stderr or result.stdout)
        page=json.loads(result.stdout)
        if len(result.stdout.encode())>6000:
            raise ValueError('Page byte budget exceeded')
        return page
    for row in rows:
        manifest=Path(row['path']);root=manifest.parent
        if sha(manifest)!=row['sha256']:
            raise ValueError('Publication seal changed')
        m=checked(root);base=m['base_sha'];group=m['material_group']
        pairs.setdefault(base,{})[group]=(root,m)
        for original,exported in [('investigation_reader.py','read.py'),('scope_view.py','scope_view.py')]:
            if sha(source/original)!=m['files'][exported]:raise ValueError('Mixed wrapper versions')
        if sha(PUBLIC/'investigation.py')!=m['files']['investigation.py']:
            raise ValueError('Mixed audit versions')
        if group=='D' and sha(source/'dynamic_view_v2.py')!=m['files']['dynamic_view_v2.py']:
            raise ValueError('Mixed dynamic versions')
        checks.append({'base_sha':base,'group':group,'inventory_hashes_verified':len(m['files'])})
    for base,pair in sorted(pairs.items()):
        c,cm=pair['C'];d,dm=pair['D']
        for name in ('.evidence.sqlite3','.search.sqlite3','.maintenance.sqlite3'):
            if cm['files'][name]!=dm['files'][name]:raise ValueError('C/D static/search mismatch')
        original=(previous/'execution-root'/cfg['test_intention']['artifacts'][base]['path']).parent
        om=json.loads((original/'manifest.json').read_text())
        if om['files']['.dynamic.sqlite3']!=dm['files']['.dynamic.sqlite3']:
            raise ValueError('Coverage changed')
        if {k:v for k,v in om['files'].items() if k.startswith('dynamic/')}!={k:v for k,v in dm['files'].items() if k.startswith('dynamic/')}:
            raise ValueError('Graphs changed')
        cpage=invoke(c,['search','--query','spider'])
        dpage=invoke(d,['search','--query','spider'])
        if cpage!=dpage:raise ValueError('Paired search/cursor mismatch')
        old=invoke(original,['search','--query','spider'])
        if cpage['items']!=old['items']:raise ValueError('Ranked search changed')
        cs=invoke(c,['scope','--kind','annotation','--path','tests/test_spider*.py'])
        ds=invoke(d,['scope','--kind','annotation','--path','tests/test_spider*.py'])
        if cs!=ds:raise ValueError('Paired static scope changed')
    pages=json.loads((replay/'pages.json').read_text());page_checks=0;traces=0;prefix_checks=0
    observation_path=previous/'analysis/ti-dynamic-usage-20261116-v1/observations.json'
    if sha(observation_path)!=seal['sources'][str(observation_path)]:
        raise ValueError('Observation source changed')
    observed={(q['task_id'],q['method'],q['line']):q for q in json.loads(observation_path.read_text()) if q['op']=='trace'}
    connections={}
    for row in pages:
        base=row['base_sha'];root=pairs[base]['D'][0]
        if base not in connections:connections[base]=(dynamic_view.connect(root),reader.connect(root))
        db,evidence=connections[base]
        if row['command']=='shared' and row['pair'] is None:
            status=dynamic_view.metadata(db,row['seed'])
            if status['provided']:
                # Independently derive the ordered neighbor list, without view helper.
                ranked=[r[0] for r in db.execute('''SELECT b.test_id FROM coverage a
                    JOIN coverage b ON a.function=b.function JOIN frequencies f ON f.function=a.function
                    WHERE a.test_id=? AND b.test_id!=? AND a.depth<=2 AND b.depth<=2
                    GROUP BY b.test_id ORDER BY MIN(f.tests),COUNT(*) DESC,b.test_id''',(row['seed'],row['seed']))]
                new=row['new'];visible=[r['id'] for r in new['items']]
                if visible!=ranked[new['offset']:new['offset']+len(visible)] or new['total_units']!=len(ranked):
                    raise ValueError('Neighbor order/membership changed')
                if len(set(visible))!=len(visible) or row['seed'] in visible:
                    raise ValueError('Duplicate/self neighbor')
                if row['cohort']=='frozen_candidates' and prefix_checks<3:
                    full=reader.page(dynamic_view.shared_rows(db,evidence,row['seed']))
                    if full['items']!=row['old']['items']:raise ValueError('Synthetic old visible prefix differs')
                    prefix_checks+=1
                page_checks+=1
        elif row['command']=='trace':
            query=observed[row['task_id'],row['method'],row['line']]
            args=query['args'];instance=args[args.index('--instance')+1] if '--instance' in args else None
            old=dynamic_view.trace_rows(root,db,row['seed'],int(query['depth']),instance)
            new=dynamic_view_v2.trace_rows(root,db,row['seed'],int(query['depth']),instance)
            if Counter(reader.encoded(r) for r in old)!=Counter(reader.encoded(r) for r in new if 'key_path' not in r):
                raise ValueError('Trace inventory/edges dropped')
            traces+=1
    for db,evidence in connections.values():db.close();evidence.close()
    report={'status':'PASS','materials':len(rows),'bases':len(pairs),
            'all_inventory_hashes_verified':True,'C_D_static_and_search_databases_equal':True,
            'search_rankings_unchanged':True,'C_D_search_pages_and_cursors_equal':True,
            'C_D_static_scope_equal':True,'coverage_and_all_original_graphs_unchanged':True,
            'complete_seed_neighbor_pages_independently_verified':page_checks,
            'trace_full_inventory_equivalence_queries':traces,
            'old_prefix_page_probes':prefix_checks,
            'material_checks':checks,'new_model_calls':0,'new_test_executions':0}
    write(replay/'acceptance.json',report)
    print(json.dumps({k:v for k,v in report.items() if k!='material_checks'}))
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--replay',type=Path,required=True);parser.add_argument('--previous',type=Path,required=True)
    args=parser.parse_args();run(args.replay,args.previous)


if __name__=='__main__':main()
