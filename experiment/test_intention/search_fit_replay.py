"""Transfer-only replay of frozen B0/B1 queries; never used to fit parameters."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import numpy as np
from . import search_fit as core


def replay_base(job):
    from . import search_fit_trial as t
    base,queries,tasks,weights,models,folds=job
    root=t.QUERY_RUN/'execution-root/experiment-artifacts/b01/B0'/base
    engine=t.module(root/'search_view.py','replay_engine')
    documents,stats=engine.load_index(root);ids=[d['id'] for d in documents]
    assert ids==sorted(ids)
    fields=t.read(root/'field-contract.json')['fields'];assert fields[:10]==list(core.FIELDS)
    graph=core.graph_posts(t.gzip_read(t.ROOT/'graphs'/(base+'.json.gz')),ids)
    targets=t.labels(tasks);taskmap={x['task_id']:x for x in tasks};records=[];checks=0
    for query in queries:
        x,eligible=core.features(engine,documents,stats,query['query'],query['fields'],query['mode'],query['file'],fields)
        assert int(sum(eligible))==query['matches']
        # Compare decomposed scores against the frozen B0 implementation.
        for i in np.flatnonzero(eligible)[:5]:
            _,hits=engine.matches(documents[i],query['query'],query['mode'],query['fields'])
            expected=engine.score(documents[i],query['query'],hits,stats,'field-bm25-v1',query['fields'])
            assert abs(expected-float(x[i]@weights['B0']))<1e-8*max(1,abs(expected));checks+=1
        scope=np.array([not query['file'] or d['path']==query['file'] for d in documents],dtype=bool)
        for taskid in sorted({source['task_id'] for source in query['sources']}):
            target=targets[taskid];assert target<=set(ids)
            data={**taskmap[taskid],'ids':ids,'x':x,'eligible':eligible,'scope':scope,
                  'gold':np.array([i in target for i in ids],dtype=bool),'gold_count':len(target)}
            fold=str(folds[taskid])
            for variant,w in weights.items():
                ranked=core.order(x@w,eligible)
                row=t.result(data,ranked,eligible,variant,fold);t.verify_prediction(row,target)
                row.update(query_key=query['key'],nonempty_literal=bool(sum(eligible)));records.append(row)
                ranked,expanded=core.graph_predict(data,w,graph,models[fold][variant]['selected']['parameters'])
                row=t.result(data,ranked,expanded,variant+'+shared',fold);t.verify_prediction(row,target)
                row.update(query_key=query['key'],nonempty_literal=bool(sum(eligible)));records.append(row)
    path=t.ROOT/'actual-query-rows'/(base+'.json.gz');t.gzip_write(path,records)
    metrics=[{k:v for k,v in row.items() if k!='prediction'} for row in records]
    return {'base_sha':base,'path':str(path),'sha256':t.sha(path),'rows':len(records),'score_checks':checks,'metrics':metrics}


def summarize(rows):
    output={}
    for variant in sorted({r['variant'] for r in rows}):
        groups=defaultdict(list)
        for row in rows:
            if row['variant']==variant:groups[row['task_id']].append(row)
        positive={k:v for k,v in groups.items() if v[0]['gold']}
        summary={'tasks':len(groups),'positive_tasks':len(positive),'task_query_pairs':sum(map(len,groups.values()))}
        for k in core.KS:
            for metric in ['recall','ndcg']:
                summary[metric+str(k)]=float(np.mean([np.mean([r[metric+str(k)] for r in v]) for v in positive.values()]))
            summary['mean_query_hit_rate'+str(k)]=float(np.mean([np.mean([r['hits'+str(k)]>0 for r in v]) for v in positive.values()]))
        summary['candidate_ceiling']=float(np.mean([np.mean([r['candidate_gold']/r['gold'] for r in v]) for v in positive.values()]))
        output[variant]=summary
    return output


def replay(static,graph):
    from . import search_fit_trial as t
    plan=t.read(t.ROOT/'plan.json');reference=plan['actual_query_sources']
    for path,digest in reference.items():assert t.sha(path)==digest
    queries=t.read(t.QUERY_RUN/'host-comparison/rank-audit-v2/queries.json')
    grouped=defaultdict(list)
    for query in queries:grouped[query['base']].append(query)
    tasks=plan['tasks'];weights={'uniform':np.ones(15),'B0':np.r_[core.B0,np.ones(5)],
                                'learned':np.r_[static['models']['scrapy/scrapy']['weights'],np.ones(5)]}
    jobs=[(base,qs,[task for task in tasks if task['base_sha']==base],weights,graph['models'],graph['folds']) for base,qs in sorted(grouped.items())]
    results=[];metrics=[]
    with ProcessPoolExecutor(max_workers=4) as pool:
        for row in pool.map(replay_base,jobs):
            metrics.extend(row.pop('metrics'));results.append(row)
            t.progress('ACTUAL_QUERY_REPLAY',completed_bases=len(results),expected_bases=len(jobs),unique_queries=len(queries))
    document={'purpose':'transfer replay, no parameters fitted on these queries; query means inside PR then PR macro',
              'summary':summarize(metrics),'nonempty_query_summary':summarize([r for r in metrics if r['nonempty_literal']]),
              'unique_queries':len(queries),'rows':metrics,'artifacts':results,'verified_rows':sum(r['rows'] for r in results),
              'score_checks':sum(r['score_checks'] for r in results)}
    t.write(t.ROOT/'actual-query-results.json',document);return document
