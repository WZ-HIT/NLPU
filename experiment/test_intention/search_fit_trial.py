"""Offline uniform/B0/learned-weight and depth-two graph trials, host labels only."""
from collections import Counter,defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime,timezone
import gzip
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import sys
import types
import numpy as np
from . import search_fit as core

ROOT=Path('/data2/wangzuohit/NLPU-experiments/test-intention/offline-search-fit-20261120-v1')
SOURCE=ROOT.parent/'weight-audit-four-repos-20261119-v1'
TRACE=Path('/data2/wangzuohit/NLPU-experiments/test-trace/20261112-all98-v2')
QUERY_RUN=ROOT.parent/'b0-b1-experiment-20261120-v1'
SEED=20261120
GRAPH_GRID=[(0.,1,10)]+list(itertools.product((.05,.1,.2,.4),(1,3,5),(10,20,50)))

def read(path):return json.loads(Path(path).read_text())
def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);temporary=path.with_suffix(path.suffix+'.tmp')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n');temporary.replace(path)
def progress(stage,**fields):
    value={'at':datetime.now(timezone.utc).isoformat(),'stage':stage,'model_calls':0,**fields}
    write(ROOT/'progress.json',value);print(json.dumps(value,ensure_ascii=False),flush=True)
def module(path,name):
    value=types.ModuleType(name);exec(compile(path.read_text(),str(path),'exec'),value.__dict__);return value
def gzip_read(path):
    with gzip.open(path,'rt') as stream:return json.load(stream)
def gzip_write(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    with gzip.open(path,'wt',compresslevel=1) as stream:json.dump(value,stream,separators=(',',':'))

def setup():
    if (ROOT/'plan.json').exists():raise ValueError('Plan already frozen')
    old=read(SOURCE/'plan.json');tasks=old['tasks'];assert len(tasks)==226
    # Freeze choices before any new outcomes are calculated.
    plan={'version':'uniform-primary-coordinate-graph-trial-v1','seed':SEED,'tasks':tasks,
      'source_plan':{'path':str(SOURCE/'plan.json'),'sha256':sha(SOURCE/'plan.json')},
      'fields':list(core.FIELDS),'primary_baseline':'uniform_all_fields_1','additional_baseline':'B0_original_weights',
      'B0':dict(zip(core.FIELDS,core.B0.tolist())),
      'fixed_scoring':{'k1':1.2,'b':.75,'exact_bonus':1,'eligibility':'unchanged literal OR clauses'},
      'fit':{'algorithm':'coordinate_ascent','nonnegative':True,'normalization':'mean_weight_1',
             'restarts':5,'sweeps':4,'objective':['PR_macro_Recall@8','PR_macro_NDCG@8','PR_macro_Recall@20'],
             'checkpoint':'inner base-group validation only; never outer test'},
      'static_protocol':'leave one repository out; within remaining repositories split by base 4:1 fit/validation',
      'graph_protocol':'Scrapy98 five base-group folds; fixed text model trained outside Scrapy; graph settings fitted on other four folds',
      'graph_grid':GRAPH_GRID,'graph_definition':'complete-only actual-instance paths; same production function within depth 2 for both tests; resource allocation 1/depth2_test_frequency',
      'graph_expansion':'one pass from predicted text seeds; preserve all literal candidates; add top neighbors per seed; no recursive expansion',
      'zero_positive':'retain outside recall mean; no fitting information from those rows',
      'actual_query_protocol':'post-hoc transfer replay; fifteen-field B materials, ten trained weights + maintenance weights fixed at 1; same base folds as graph; aggregate queries inside each PR before macro',
      'retrospective':True,'no_independent_unseen_test_claim':True,'LLM_calls':0,'modify_frozen_B_runs':False}
    sourcefiles={}
    for path in [Path(__file__),Path(core.__file__),Path(__file__).with_name('search_fit_replay.py')]:
        destination=ROOT/'code'/path.name;destination.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(path,destination)
        sourcefiles[str(path)]=sha(path)
    plan['source_files']=sourcefiles
    queryfile=QUERY_RUN/'host-comparison/rank-audit-v2/queries.json'
    refs={str(queryfile):sha(queryfile)}
    for base in {r['base'] for r in read(queryfile)}:
        directory=QUERY_RUN/'execution-root/experiment-artifacts/b01/B0'/base
        for name in ['.search.sqlite3','field-contract.json','search_view.py']:
            refs[str(directory/name)]=sha(directory/name)
    plan['actual_query_sources']=refs
    write(ROOT/'plan.json',plan);write(ROOT/'environment.json',{'python':sys.version,'numpy':np.__version__,'platform':platform.platform()})
    progress('PLAN_FROZEN',tasks=226,bases=192)

def prepare_base(job):
    repo,base,tasks=job;cache=ROOT/'features'/repo.replace('/','__')/base
    if (cache/'complete.json').exists():return read(cache/'complete.json')
    p=SOURCE/'bases'/repo.replace('/','__')/(base+'.json.gz')
    expected=next(x['sha256'] for x in read(SOURCE/'materials.json')['bases'] if x['repository']==repo and x['base_sha']==base)
    assert sha(p)==expected
    payload=gzip_read(p);documents=sorted(payload['documents'],key=lambda x:x['id']);ids=[d['id'] for d in documents]
    assert len(ids)==len(set(ids))
    engine=module(SOURCE/'frozen-source/experiment/test_intention/search_view.py','frozen_engine')
    cache.mkdir(parents=True,exist_ok=True);write(cache/'ids.json',ids)
    files={'ids.json':sha(cache/'ids.json')};checks=0
    for task in tasks:
        x,eligible=core.features(engine,documents,payload['statistics'],task['queries'])
        assert x.shape==(len(ids),10)
        # Independent frozen implementation checks use no labels.
        for i in np.flatnonzero(eligible)[:25]:
            _,hits=engine.matches(documents[i],task['queries'],fields=core.FIELDS)
            reference=engine.score(documents[i],task['queries'],hits,payload['statistics'],'field-bm25-v1',core.FIELDS)
            assert abs(reference-float(x[i]@core.B0))<1e-8*max(1,abs(reference));checks+=1
        path=cache/(task['task_id']+'.npz');np.savez_compressed(path,x=x,eligible=eligible)
        files[path.name]=sha(path)
    record={'repo':repo,'base_sha':base,'tests':len(ids),'tasks':len(tasks),'source_sha256':expected,
            'files':files,'score_checks':checks,'labels_read':False}
    write(cache/'complete.json',record);return record

def prepare_graph(job):
    base,reference=job;destination=ROOT/'graphs'/(base+'.json.gz')
    if destination.exists():return {'base_sha':base,'sha256':sha(destination)}
    manifest=Path(reference['path']);assert sha(manifest)==reference['sha256']
    root=manifest.parent;sealed=read(manifest);assert sealed['base_sha']==base and sealed['collection_scope']=='test_body_only'
    assert sha(root/'index.json')==sealed['files']['index.json']
    index=read(root/'index.json');complete={};counts=Counter()
    for record in index['tests']:
        counts[record['coverage_status']]+=1
        if record['coverage_status']!='complete':continue
        path=root/record['path'];assert sha(path)==sealed['files'][record['path']]
        document=read(path);assert document['source_test_id']==record['id'] and document['coverage_status']=='complete'
        complete[record['id']]=core.shallow_production(document)
    gzip_write(destination,{'base_sha':base,'trace_manifest':reference,'complete':complete,'statuses':dict(counts),'labels_read':False})
    return {'base_sha':base,'sha256':sha(destination),'statuses':dict(counts),'complete':len(complete)}

def prepare():
    plan=read(ROOT/'plan.json');grouped=defaultdict(list)
    for task in plan['tasks']:grouped[(task['repo'],task['base_sha'])].append(task)
    records=[];progress('STATIC_FEATURES',completed=0,expected=len(grouped))
    with ProcessPoolExecutor(max_workers=4) as pool:
        for row in pool.map(prepare_base,[(repo,base,tasks) for (repo,base),tasks in sorted(grouped.items())]):
            records.append(row);progress('STATIC_FEATURES',completed=len(records),expected=len(grouped))
    write(ROOT/'feature-seal.json',{'bases':records,'score_checks':sum(x['score_checks'] for x in records),'labels_read':False})
    artifacts=read(TRACE/'dynamic-trace-artifacts.json')['artifacts'];bases=sorted({t['base_sha'] for t in plan['tasks'] if t['repo']=='scrapy/scrapy'})
    graphs=[]
    with ProcessPoolExecutor(max_workers=4) as pool:
        for row in pool.map(prepare_graph,[(b,artifacts[b]) for b in bases]):
            graphs.append(row);progress('GRAPH_FEATURES',completed=len(graphs),expected=len(bases))
    write(ROOT/'graph-seal.json',{'bases':graphs,'labels_read':False})

def labels(tasks):
    references=read(SOURCE/'results.json')['label_references'];new={};verified=set();out={}
    for task in tasks:
        ref=references[task['task_id']];path=Path(ref['path'])
        if str(path) not in verified:assert sha(path)==ref['sha256'];verified.add(str(path))
        if path.suffix=='.jsonl':
            if not new:new={r['task_id']:r for r in map(json.loads,path.read_text().splitlines())}
            value=new[task['task_id']]
        else:value=read(path)
        assert value['base_sha']==task['base_sha']
        out[task['task_id']]=set(value['testcases'])
    return out

def datasets(tasks):
    for seal in read(ROOT/'feature-seal.json')['bases']:
        directory=ROOT/'features'/seal['repo'].replace('/','__')/seal['base_sha']
        for name,digest in seal['files'].items():assert sha(directory/name)==digest
    for seal in read(ROOT/'graph-seal.json')['bases']:
        assert sha(ROOT/'graphs'/(seal['base_sha']+'.json.gz'))==seal['sha256']
    gold=labels(tasks);out=[];idcache={}
    for task in tasks:
        directory=ROOT/'features'/task['repo'].replace('/','__')/task['base_sha']
        if directory not in idcache:idcache[directory]=read(directory/'ids.json')
        ids=idcache[directory];target=gold[task['task_id']];assert target<=set(ids)
        with np.load(directory/(task['task_id']+'.npz')) as arrays:
            out.append({**task,'ids':ids,'x':arrays['x'],'eligible':arrays['eligible'],
              'gold':np.array([t in target for t in ids],dtype=bool),'gold_count':len(target)})
    return out

def result(data,indices,eligible,variant,fold):
    scores=core.metric(indices,data['gold'],data['gold_count'])
    scores['candidate_gold']=int(np.count_nonzero(data['gold']&eligible))
    return {'task_id':data['task_id'],'repo':data['repo'],'base_sha':data['base_sha'],'variant':variant,'fold':fold,
            'candidates':int(sum(eligible)),'prediction':[data['ids'][i] for i in indices],**scores}

def aggregate(rows):
    out={}
    for name in sorted({r['variant'] for r in rows}):
        chosen=[r for r in rows if r['variant']==name];positive=[r for r in chosen if r['gold']]
        out[name]={'tasks':len(chosen),'positive_tasks':len(positive),'gold':sum(r['gold'] for r in positive)}
        for k in core.KS:
            out[name]['recall'+str(k)]=float(np.mean([r['recall'+str(k)] for r in positive])) if positive else None
            out[name]['ndcg'+str(k)]=float(np.mean([r['ndcg'+str(k)] for r in positive])) if positive else None
            out[name]['hits'+str(k)]=sum(r['hits'+str(k)] for r in positive)
            out[name]['micro_recall'+str(k)]=sum(r['hits'+str(k)] for r in positive)/sum(r['gold'] for r in positive)
            out[name]['hit_rate'+str(k)]=float(np.mean([r['hits'+str(k)]>0 for r in positive]))
            out[name]['precision'+str(k)]=float(np.mean([r['hits'+str(k)]/r['returned'+str(k)] if r['returned'+str(k)] else 0 for r in positive]))
        out[name]['candidate_ceiling']=float(np.mean([r['candidate_gold']/r['gold'] for r in positive])) if positive else None
    return out

def static_fit(data):
    records=[];models={};repos=sorted({d['repo'] for d in data})
    for index,held in enumerate(repos):
        path=ROOT/'models'/('static-'+held.replace('/','__')+'.json')
        pool=[d for d in data if d['repo']!=held];test=[d for d in data if d['repo']==held]
        split=core.grouped_split(pool,5,SEED+index);training=[d for d in pool if split[d['task_id']]!=0 and d['gold_count']]
        validation=[d for d in pool if split[d['task_id']]==0 and d['gold_count']]
        if path.exists():model=read(path)
        else:
            progress('FIT_STATIC',held_repository=held,fit_prs=len(training),validation_prs=len(validation),test_prs=len(test))
            model=core.fit(training,validation,SEED+index)
            model.update(held_repository=held,fit_tasks=[d['task_id'] for d in training],validation_tasks=[d['task_id'] for d in validation],test_tasks=[d['task_id'] for d in test])
            write(path,model)
        assert not set(model['test_tasks'])&(set(model['fit_tasks'])|set(model['validation_tasks']))
        assert not {(d['repo'],d['base_sha']) for d in test}&{(d['repo'],d['base_sha']) for d in training+validation}
        weights={'uniform':np.ones(10),'B0':core.B0,'learned':np.array(model['weights'])}
        for d in test:
            for variant,w in weights.items():records.append(result(d,core.order(d['x']@w,d['eligible']),d['eligible'],variant,held))
        models[held]=model
    document={'summary':aggregate(records),'by_repository':{r:aggregate([x for x in records if x['repo']==r]) for r in repos},'rows':records,'models':models}
    write(ROOT/'static-results.json',document);return document

def tune_graph(training,weights,graphs):
    """A small train-only grid; cache seed/neighbor evidence, never use gold seeds."""
    performance={tuple(p):[] for p in GRAPH_GRID}
    for data in training:
        if not data['gold_count']:continue
        graph=graphs[data['base_sha']]
        # Reuse graph propagation for the four different mixture weights.
        predictions={}
        for p in GRAPH_GRID:
            lam,m,limit=p
            if not lam:indices=core.order(data['x']@weights,data['eligible'],20)
            else:
                key=(m,limit)
                if key not in predictions:predictions[key]=core.graph_candidates(data,weights,graph,m,limit)
                values,eligible=predictions[key]
                if isinstance(values,tuple):
                    text,g=values;indices=core.order((1-lam)*text+lam*g,eligible,20)
                else:indices=core.order(values,eligible,20)
            metrics=core.metric(indices,data['gold'],data['gold_count'])
            performance[tuple(p)].append([metrics['recall8'],metrics['ndcg8'],metrics['recall20']])
    summary=[{'parameters':list(p),'objective':list(map(float,np.mean(v,axis=0)))} for p,v in performance.items()]
    chosen=max(summary,key=lambda r:(*r['objective'],-r['parameters'][0],-r['parameters'][1],-r['parameters'][2]))
    return {'selected':chosen,'grid':summary,'fit_tasks':[d['task_id'] for d in training]}

def graph_fit(data,static):
    selected=[d for d in data if d['repo']=='scrapy/scrapy'];folds=core.grouped_split(selected,5,SEED)
    graphs={}
    for d in selected:
        base=d['base_sha']
        if base not in graphs:graphs[base]=core.graph_posts(gzip_read(ROOT/'graphs'/(base+'.json.gz')),d['ids'])
    weights={'uniform':np.ones(10),'B0':core.B0,'learned':np.array(static['models']['scrapy/scrapy']['weights'])}
    records=[];models={}
    for fold in range(5):
        training=[d for d in selected if folds[d['task_id']]!=fold];test=[d for d in selected if folds[d['task_id']]==fold]
        models[str(fold)]={}
        for variant,w in weights.items():
            path=ROOT/'models'/f'graph-{fold}-{variant}.json'
            if path.exists():model=read(path)
            else:
                progress('FIT_GRAPH',fold=fold,text_variant=variant,fit_prs=len(training),test_prs=len(test))
                model=tune_graph(training,w,graphs);write(path,model)
            assert not set(model['fit_tasks'])&{d['task_id'] for d in test}
            assert not {d['base_sha'] for d in training}&{d['base_sha'] for d in test}
            models[str(fold)][variant]=model
            p=model['selected']['parameters']
            for d in test:
                ranked=core.order(d['x']@w,d['eligible']);records.append(result(d,ranked,d['eligible'],variant,fold))
                ranked,eligible=core.graph_predict(d,w,graphs[d['base_sha']],p)
                records.append(result(d,ranked,eligible,variant+'+shared',fold))
    document={'summary':aggregate(records),'rows':records,'models':models,'folds':folds,
              'trace_statuses':dict(sum((Counter(gzip_read(ROOT/'graphs'/(b+'.json.gz'))['statuses']) for b in graphs),Counter()))}
    write(ROOT/'graph-results.json',document);return document

def verify_prediction(row,target):
    """Independent set-based recomputation, without core.metric/order."""
    prediction=row['prediction'];assert len(prediction)==len(set(prediction))
    assert row['gold']==len(target)
    for k in (8,20,100):
        returned=prediction[:k];hits=len(set(returned)&target)
        assert hits==row['hits'+str(k)] and len(returned)==row['returned'+str(k)]
        if target:
            assert abs(row['recall'+str(k)]-hits/len(target))<1e-12
            expected=sum(1/math.log2(i+2) for i,t in enumerate(returned) if t in target)/sum(1/math.log2(i+2) for i in range(min(k,len(target))))
            assert abs(row['ndcg'+str(k)]-expected)<1e-12

def comparisons(rows):
    by={}
    for row in rows:
        if row['gold']:by.setdefault(row['variant'],{})[row['task_id']]=row
    output={};rng=np.random.default_rng(SEED)
    for variant,records in by.items():
        if variant=='uniform':continue
        tasks=sorted(records.keys()&by['uniform'].keys());basegroups=defaultdict(list)
        for task in tasks:basegroups[(records[task]['repo'],records[task]['base_sha'])].append(task)
        clusters=list(basegroups.values());ci=[]
        for _ in range(2000):
            sample=[t for i in rng.integers(len(clusters),size=len(clusters)) for t in clusters[i]]
            ci.append(float(np.mean([records[t]['recall8']-by['uniform'][t]['recall8'] for t in sample])))
        differences=[records[t]['recall8']-by['uniform'][t]['recall8'] for t in tasks]
        output[variant]={'versus':'uniform','tasks':len(tasks),'base_groups':len(clusters),'recall8_delta':float(np.mean(differences)),
            'improved':sum(d>1e-12 for d in differences),'worsened':sum(d<-1e-12 for d in differences),'tied':sum(abs(d)<=1e-12 for d in differences),
            'descriptive_base_cluster_bootstrap_95':list(map(float,np.quantile(ci,[.025,.975])))}
    return output

def finish(static,graph,replay):
    checks=[]
    targets=labels(read(ROOT/'plan.json')['tasks'])
    for panel,document in [('static',static),('graph',graph)]:
        for row in document['rows']:
            verify_prediction(row,targets[row['task_id']])
            assert all(row['hits8']<=row['hits20']<=row['hits100']<=row['gold'] for _ in [0])
        checks.append({'panel':panel,'rows':len(document['rows']),'status':'PASS'})
    assert all(sha(p)==v for p,v in read(ROOT/'plan.json')['source_files'].items())
    checks.append({'panel':'actual_queries','independently_verified_rows':replay['verified_rows'],'status':'PASS'})
    write(ROOT/'comparisons.json',{'static':comparisons(static['rows']),'graph':comparisons(graph['rows'])})
    write(ROOT/'verification.json',{'status':'PASS','checks':checks,'source_code_unchanged':True})
    write(ROOT/'completion.json',{'status':'COMPLETE','model_calls':0,'result_sha256':{name:sha(ROOT/name) for name in ['static-results.json','graph-results.json','actual-query-results.json','comparisons.json','verification.json']}})
    progress('COMPLETE',static=static['summary'],graph=graph['summary'])

def main():
    action=sys.argv[1] if len(sys.argv)>1 else 'all'
    if action=='setup':setup();return
    if action=='prepare':prepare();return
    if not (ROOT/'plan.json').exists():setup()
    if not (ROOT/'graph-seal.json').exists():prepare()
    for path,digest in read(ROOT/'plan.json')['source_files'].items():assert sha(path)==digest
    data=datasets(read(ROOT/'plan.json')['tasks']);static=static_fit(data);graph=graph_fit(data,static)
    from .search_fit_replay import replay
    actual=replay(static,graph);finish(static,graph,actual)

if __name__=='__main__':main()
