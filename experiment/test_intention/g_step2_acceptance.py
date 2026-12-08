"""Publish and replay G step two on the approved bases; no Agent/model/container."""
import argparse
from collections import Counter
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from . import g_bundle,g_reader,g_search,static_ti_reader
from .static_call_graph import read_bytes,sha,write_json

PROJECT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(PROJECT/'sdd-bench/scrapy-sdd'))
from batch.public_detect import iteration,contract
from batch import g_iteration


def call(root,args):
    output=io.StringIO()
    with redirect_stdout(output):code=g_reader.main(args,root=root)
    if code:raise ValueError(output.getvalue())
    return json.loads(output.getvalue())


def replay(material,repository,directory):
    with static_ti_reader.connect(material) as db:
        ids=[r[0] for r in db.execute('SELECT id FROM tests ORDER BY id')]
        expected=g_search.search(db,['test'])
    actual=call(material,['search','--query','test'])
    if [(r['identity'],r['score']) for r in actual['items']] != [(r['identity'],r['score']) for r in expected[:100]]:
        raise ValueError('G calibrated search scoring/ranking mismatch')
    if len(actual['items'])!=min(100,len(expected)) or any(len(r['snippet'])>120 for r in actual['items']):
        raise ValueError('Compact search display changed')
    identity=ids[0]
    with static_ti_reader.connect(material) as db:
        original=static_ti_reader.load(db,identity)
    if {**call(material,['show',identity]),**call(material,['show',identity,'--page','2'])}!=original:
        raise ValueError('TI pages changed')
    menu=call(material,['menu',identity])
    if set(menu)!={'test','test intention','shared','call tree'}:
        raise ValueError('Unexpected menu')
    intention=menu['test intention']
    if (set(intention)!={'page1','page2','read'} or
            intention['read']!='match TEST_ID --ref /FIELD_PATH' or
            intention['page1']!=list(static_ti_reader.FIELDS[:10]) or
            intention['page2']!=list(static_ti_reader.FIELDS[10:])+['location','evidence','uncertainties','extraction'] or
            'root_depth' in menu['call tree']):
        raise ValueError('Unexpected field navigation')
    for field in intention['page1']+intention['page2']:
        expected_field=original
        for part in field.split('.'):
            expected_field=expected_field[part]
        if call(material,['match',identity,'--ref','/'+field.replace('.','/')])['value']!=expected_field:
            raise ValueError('Field reader changed TI content')
    if call(material,['tree',identity])['test_id']!=identity:
        raise ValueError('Wrong tree')
    with iteration.connect(material,'.dynamic.sqlite3') as db:
        seeds=[r[0] for r in db.execute('''SELECT c.test_id FROM coverage c JOIN methods m ON m.id=c.test_id
            WHERE m.status='complete' GROUP BY c.test_id ORDER BY COUNT(*) DESC,c.test_id LIMIT 2''')]
    if not seeds:seeds=[identity]
    expected_context=iteration.make_context(material,'offline-probe','openspec','offline-step2',
                                             'offline-frozen-workspace','offline-task')
    iteration.initialize(directory,expected_context)
    first={'round':1,'seeds':seeds,'upsert':[{'id':seeds[0],'state':'selected','reason':'Offline protocol probe, not an experimental prediction'}],
           'enqueue':seeds[1:],'more_leads':True,'converged':False}
    receipt=iteration.commit(directory,material,first)
    with iteration.connect(material,'.dynamic.sqlite3') as db:
        expected_neighbors={}
        placeholders=','.join('?' for _ in seeds)
        for target,count,frequency in db.execute(f'''SELECT b.test_id,COUNT(DISTINCT a.function),MIN(f.tests)
            FROM coverage a JOIN coverage b ON a.function=b.function
            JOIN frequencies f ON f.function=a.function JOIN methods m ON m.id=b.test_id AND m.status='complete'
            WHERE a.test_id IN ({placeholders}) AND a.depth<=2 AND b.depth<=2
            AND b.test_id NOT IN ({placeholders}) GROUP BY b.test_id''',seeds+seeds):
            expected_neighbors[target]=(count,frequency)
    all_neighbors=[];offset=0
    while True:
        page=iteration.neighbors(directory,material,offset)
        all_neighbors+=page['items']
        if page['next_offset'] is None:break
        offset=page['next_offset']
    if {r['identity']:(r['shared_functions'],r['rarest_function_test_count']) for r in all_neighbors}!=expected_neighbors:
        raise ValueError('Neighbor union lost/double-counted members')
    if all_neighbors!=sorted(all_neighbors,key=lambda r:(r['rarest_function_test_count'],-r['shared_functions'],r['identity'])):
        raise ValueError('Neighbor ordering changed')
    # The standalone reader loads only copied frozen modules, not this checkout.
    standalone=subprocess.run([sys.executable,str(material/'read.py'),'neighbors','--directory',str(directory)],
                              check=True,capture_output=True,text=True)
    if json.loads(standalone.stdout)['total']!=len(expected_neighbors):
        raise ValueError('Standalone neighbor reading failed')
    if all_neighbors:
        row=all_neighbors[0]
        paths=call(material,['shared',row['seeds'][0],'--with',row['identity'],'--directory',str(directory)])
        if not paths['items']:raise ValueError('Missing frozen bilateral paths')
    # First committed round is valid even when there are pending candidates.
    execution=directory/'offline-execution';execution.mkdir()
    (execution/'agent.jsonl').write_text(json.dumps({'type':'turn.failed','error':{
        'message':'shared rollout token budget exhausted'}})+'\n')
    recovered=g_iteration.finish(directory,material,execution,repository,expected_context,'offline-frozen-workspace')
    if recovered['status']!='ROLLOUT_RECOVERED' or recovered['snapshot']!=receipt['snapshot']:
        raise ValueError('Recovery failed')
    # Continue only the offline protocol simulation, then normal convergence.
    update=[{'id':s,'state':'excluded','reason':'Offline withdrawal demonstrates reversible judgments'} for s in seeds]
    iteration.commit(directory,material,{'round':2,'upsert':update,'more_leads':False,'converged':True})
    iteration.finalize(directory,material)
    (execution/'agent.jsonl').write_text('{"type":"turn.completed"}\n')
    normal=g_iteration.finish(directory,material,execution,repository,expected_context,'offline-frozen-workspace')
    if normal['status']!='NORMAL' or normal['confirmed']!=0:
        raise ValueError('Normal empty delivery failed')
    return {'status':'PASS','tests':len(ids),'search_results':len(expected),
            'search_first_page':len(actual['items']),'pool_size':len(expected_neighbors),
            'seed_count':len(seeds),'budget_recovery':recovered,'normal_delivery':normal,
            'models_called':0,'target_tests_executed':0,'experimental_prediction':False}


def run(graph_root,output):
    graph_root,output=Path(graph_root),Path(output)
    if output.exists():raise ValueError('Use fresh step-two output')
    scope=json.loads(read_bytes(graph_root/'scope.json'))
    verification=json.loads(read_bytes(graph_root/'verification.json'))
    if verification['status']!='VERIFIED' or verification['base_count']!=len(scope['bases']):
        raise ValueError('Step-one publication is not verified')
    output.mkdir(parents=True)
    status={'stage':'BUILDING_OFFLINE','completed':0,'bases':len(scope['bases']),'results':[],'models_called':0}
    write_json(output/'progress.json',status)
    try:
        for row in scope['bases']:
            base=row['base_sha'];material=output/'materials'/base
            print(json.dumps({'event':'building','base':base,'completed':status['completed'],'total':len(scope['bases'])}),flush=True)
            manifest=g_bundle.build(Path(row['material_manifest']).parent,graph_root/base,material)
            result=replay(material,Path(row['repository']),output/'simulations'/base)
            result.update(base_sha=base,manifest_sha256=sha(material/'manifest.json'),
                          unchanged_ti=manifest['files']['.ti.sqlite3']==row['ti_sha256'],
                          unchanged_shared=manifest['files']['.dynamic.sqlite3']==row['shared_sha256'])
            if not result['unchanged_ti'] or not result['unchanged_shared']:
                raise ValueError('TI/shared changed')
            write_json(output/'simulations'/base/'verification.json',result)
            status['results'].append(result);status['completed']+=1
            write_json(output/'progress.json',status)
            print(json.dumps({'event':'verified','completed':status['completed'],'total':len(scope['bases']),
                              'tests':result['tests'],'pool_size':result['pool_size']}),flush=True)
        acceptance={'status':'PASS','base_count':len(scope['bases']),'pr_count':scope['pr_count'],
                    'test_count':sum(r['tests'] for r in status['results']),
                    'models_called':0,'target_tests_executed':0,'containers_started':0,
                    'step1_scope_sha256':sha(graph_root/'scope.json'),
                    'unit':'offline protocol simulations, not G experimental predictions',
                    'artifacts':{r['base_sha']:{'path':str((output/'materials'/r['base_sha']/'manifest.json').resolve()),
                                             'sha256':r['manifest_sha256']} for r in status['results']}}
        write_json(output/'acceptance.json',acceptance)
        validate_publication(graph_root,output)
        status['stage']='VERIFIED_OFFLINE';write_json(output/'progress.json',status)
        return acceptance
    except BaseException as error:
        status.update(stage='FAILED',error=str(error));write_json(output/'progress.json',status)
        if (output/'acceptance.json').exists():
            failed=json.loads(read_bytes(output/'acceptance.json'))
            failed.update(status='INVALIDATED',reason=str(error));write_json(output/'acceptance.json',failed)
        raise


def validate_publication(graph_root,output):
    graph_root,output=Path(graph_root),Path(output)
    scope=json.loads(read_bytes(graph_root/'scope.json'))
    old=json.loads(read_bytes(graph_root/'verification.json'))
    release=json.loads(read_bytes(output/'acceptance.json'))
    expected={r['base_sha']:r['bundle_manifest_sha256'] for r in old['bundles']}
    if (old['scope_sha256']!=sha(graph_root/'scope.json') or release['step1_scope_sha256']!=old['scope_sha256'] or
            set(release['artifacts'])!=set(expected)):
        raise ValueError('Publication scope changed')
    count=0
    for row in scope['bases']:
        base=row['base_sha'];root=output/'materials'/base
        value=g_bundle.frozen.validate(root)
        graph=json.loads(read_bytes(graph_root/base/'manifest.json'))
        if (sha(graph_root/base/'manifest.json')!=expected[base] or
                sha(root/'manifest.json')!=release['artifacts'][base]['sha256'] or
                value['parent_tree_manifest_sha256']!=expected[base] or
                value['parent_ti_manifest_sha256']!=row['material_manifest_sha256']):
            raise ValueError('Frozen parent pins changed')
        if (value['files']['.ti.sqlite3']!=row['ti_sha256'] or value['files']['.dynamic.sqlite3']!=row['shared_sha256'] or
                value['files']['trees.jsonl']!=graph['files']['test_trees.jsonl'] or
                value['iteration_sha256']!=sha(g_bundle.PUBLIC/'iteration.py')):
            raise ValueError('Frozen content changed')
        with sqlite3.connect((root/'.trees.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as new, \
                sqlite3.connect((graph_root/base/'calls.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as original:
            if list(new.execute('SELECT id,offset,length,sha256 FROM trees ORDER BY id'))!=list(original.execute('SELECT id,offset,length,sha256 FROM test_trees ORDER BY id')):
                raise ValueError('Tree record index changed')
        count+=value['test_count']
    if count!=release['test_count'] or count!=old['totals']['tests']:
        raise ValueError('Publication test count changed')
    result={'status':'PASS','bases':len(expected),'tests':count,'step1_parent_pins_verified':True,
            'all_ti_shared_bytes_unchanged':True,'all_tree_records_unchanged':True,
            'acceptance_sha256':sha(output/'acceptance.json')}
    write_json(output/'pin-verification.json',result)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--graphs',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    args=p.parse_args()
    if args.verify_only:
        result=validate_publication(args.graphs,args.output)
    else:
        run(args.graphs,args.output)
        result=json.loads(read_bytes(args.output/'pin-verification.json'))
    print(json.dumps(result),flush=True)


if __name__=='__main__':main()
