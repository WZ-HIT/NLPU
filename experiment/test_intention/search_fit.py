"""Host-only ranking fitting and one-pass graph expansion; no model API calls."""
from collections import defaultdict
import math
import random
import numpy as np

FIELDS=('identity','path','owner','dependencies','facts.assertions','facts.assignments',
        'facts.calls','facts.conditions','facts.mock','facts.parameters')
B0=np.array([8,5,5,2,3,2,4,1,4,1],dtype=float)
KS=(8,20,100)

def features(engine,documents,statistics,queries,selected=(),mode='or',file=None,fields=FIELDS):
    """All candidate features and eligibility, independent of target labels."""
    x=np.zeros((len(documents),len(fields)),dtype=np.float64);eligible=np.zeros(len(documents),dtype=bool)
    terms=set(engine.tokens(' '.join(queries)));n=statistics['n']
    idf={q:math.log(1+(n-statistics['df'].get(q,0)+.5)/(statistics['df'].get(q,0)+.5)) for q in terms}
    columns={f:i for i,f in enumerate(fields)}
    for i,doc in enumerate(documents):
        if file and doc['path']!=file:continue
        allowed,hits=engine.matches(doc,queries,mode,selected)
        eligible[i]=allowed
        if not queries:continue
        for f,vector in doc['vectors'].items():
            if f not in columns or selected and f not in selected:continue
            length=sum(vector.values());average=statistics['avg'].get(f) or 1
            x[i,columns[f]]=sum(idf[q]*vector[q]*2.2/(vector[q]+1.2*(.25+.75*length/average)) for q in sorted(terms&vector.keys()))
        for field,query in hits:
            f=field['field']
            if f in columns and field['text'].casefold()==query.casefold():
                x[i,columns[f]]+=sum(idf[q] for q in sorted(set(engine.tokens(query))))
    return x,eligible

def order(scores,eligible,k=100):
    """IDs must be sorted beforehand. Exact score ties preserve that ID order."""
    active=np.flatnonzero(eligible)
    if not len(active):return active
    if len(active)>k:
        boundary=np.partition(scores[active],len(active)-k)[len(active)-k]
        active=active[scores[active]>=boundary]
    return active[np.argsort(-scores[active],kind='stable')[:k]]

def metric(indices,gold,total_gold):
    hits=np.array([bool(gold[i]) for i in indices],dtype=bool)
    out={'gold':total_gold,'candidate_gold':int(np.count_nonzero(gold))}
    for k in KS:
        values=hits[:k];dcg=float(sum(v/math.log2(i+2) for i,v in enumerate(values)))
        ideal=sum(1/math.log2(i+2) for i in range(min(total_gold,k)))
        out['recall'+str(k)]=int(sum(values))/total_gold if total_gold else None
        out['ndcg'+str(k)]=dcg/ideal if ideal else None
        out['hits'+str(k)]=int(sum(values))
        out['returned'+str(k)]=len(values)
    return out

def objective(datasets,weights):
    values=[]
    for data in datasets:
        if not data['gold_count']:continue
        ranked=order(data['x']@weights,data['eligible'],20)
        scores=metric(ranked,data['gold'],data['gold_count'])
        values.append((scores['recall8'],scores['ndcg8'],scores['recall20']))
    if not values:return (0.,0.,0.)
    return tuple(np.mean(values,axis=0))

def normalize(weights):
    weights=np.maximum(np.asarray(weights,dtype=float),0)
    return weights*(len(weights)/sum(weights)) if sum(weights) else np.ones(len(weights))

def fit(training,validation,seed,restarts=5,sweeps=4):
    """Steps optimize fit labels; checkpoint selection uses validation labels only."""
    rng=random.Random(seed);dimensions=training[0]['x'].shape[1]
    starts=[np.ones(dimensions),normalize(B0)]
    starts.extend(normalize([rng.uniform(.05,2) for _ in range(dimensions)]) for _ in range(restarts-2))
    best=None;history=[];evaluations=0
    for restart,start in enumerate(starts):
        weights=normalize(start);score=objective(training,weights);evaluations+=1
        def checkpoint():
            nonlocal best
            value=objective(validation,weights);distance=float(np.sum((weights-1)**2))
            key=(*value,-distance)
            if best is None or key>best[0]:best=(key,weights.copy(),score,restart)
        checkpoint()
        for sweep in range(sweeps):
            changed=False;columns=list(range(dimensions));rng.shuffle(columns)
            for column in columns:
                champion=(score,weights)
                proposals={0.,.125,.25,.5,1.,2.,4.,8.,float(weights[column]*.5),float(weights[column]*2)}
                for value in sorted(proposals):
                    candidate=weights.copy();candidate[column]=value;candidate=normalize(candidate)
                    trial=objective(training,candidate);evaluations+=1
                    if trial>champion[0]:champion=(trial,candidate)
                if champion[0]>score:
                    score,weights=champion;changed=True;checkpoint()
            history.append({'restart':restart,'sweep':sweep,'fit_objective':list(map(float,score))})
            if not changed:break
    return {'weights':list(map(float,best[1])),'validation_objective':list(map(float,best[0][:3])),
            'fit_objective':list(map(float,best[2])),'selected_restart':best[3],
            'function_evaluations':evaluations,'history':history}

def shallow_production(document):
    """Do not invent a path by joining edges from different test instances."""
    valid={r['execution_id'] for r in document['instances'] if r['evidence_status']=='valid'}
    adjacency=defaultdict(lambda:defaultdict(set))
    for edge in document['edges']:
        support=set(edge['supporting_instances'])
        if not support or not support<=valid:raise ValueError('Invalid instance provenance')
        for instance in support:adjacency[instance][edge['caller']].add(edge['callee'])
    root=document['source_test_id'];reached=set()
    for graph in adjacency.values():
        first=graph[root];reached.update(first)
        for child in first:reached.update(graph[child])
    return sorted(reached&set(document['production_covered_functions']))

def graph_posts(graph,ids):
    positions={identity:i for i,identity in enumerate(ids)};posts=defaultdict(list);functions={}
    for identity,values in graph['complete'].items():
        if identity not in positions:continue
        i=positions[identity];functions[i]=values
        for f in values:posts[f].append(i)
    return {'functions':functions,'posts':dict(posts),'cache':{}}

def related(graph,seed,n):
    if seed not in graph['cache']:
        weights=np.zeros(n,dtype=float)
        for function in graph['functions'].get(seed,[]):
            neighbors=graph['posts'][function]
            weights[neighbors]+=1/len(neighbors)
        weights[seed]=0
        graph['cache'][seed]=(weights,order(weights,weights>0,50))
    return graph['cache'][seed]

def graph_candidates(data,weights,graph,m,limit):
    text=data['x']@weights;seeds=order(text,data['eligible'],m)
    if not len(seeds):return text.copy(),data['eligible'].copy()
    scope=data.get('scope',np.ones(len(text),dtype=bool))
    maximum=float(np.max(text[scope])) if np.any(scope) else 1.
    text=text/(maximum or 1.);g=np.zeros(len(text));eligible=data['eligible'].copy()
    for seed in seeds:
        scores,_=related(graph,int(seed),len(text));neighbors=order(scores,(scores>0)&scope,limit);eligible[neighbors]=True
        g+=max(float(text[seed]),0)*scores
    if np.max(g)>0:g/=np.max(g)
    return (text,g),eligible

def graph_predict(data,weights,graph,parameters):
    lam,m,limit=parameters
    if not lam:return order(data['x']@weights,data['eligible'],100),data['eligible']
    values,eligible=graph_candidates(data,weights,graph,m,limit)
    if not isinstance(values,tuple):return order(values,eligible,100),eligible
    text,g=values
    return order((1-lam)*text+lam*g,eligible,100),eligible

def grouped_split(items,folds,seed):
    """Balance whole base groups; no PR/base can appear on both sides."""
    grouped=defaultdict(list)
    for item in items:grouped[(item['repo'],item['base_sha'])].append(item['task_id'])
    rng=random.Random(seed);keys=list(grouped);rng.shuffle(keys);keys.sort(key=lambda k:-len(grouped[k]))
    assigned={};sizes=[0]*folds
    for key in keys:
        fold=min(range(folds),key=lambda f:sizes[f]);sizes[fold]+=len(grouped[key])
        for identity in grouped[key]:assigned[identity]=fold
    return assigned
