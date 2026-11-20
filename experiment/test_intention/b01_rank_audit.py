"""Offline, fixed-query B0/B1 ranking replay. Never executes logged commands."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
import shlex
import sqlite3
from statistics import mean
import types

DEFAULT=Path('/data2/wangzuohit/NLPU-experiments/test-intention/b0-b1-experiment-20261120-v1')
KS=(8,20,100)

def read(path):return json.loads(Path(path).read_text())
def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def encoded(value):return json.dumps(value,ensure_ascii=False,separators=(',',':'))

def parse(command):
    """Accept a literal reader CLI; reject loops, Python wrappers and expansions."""
    outer=shlex.split(command)
    if len(outer)>=3 and Path(outer[0]).name in ('bash','sh') and outer[1] in ('-c','-lc'):
        command=outer[2]
    if '\n' in command or command.lstrip().startswith(('for ','while ')):
        raise ValueError('compound_or_dynamic_shell')
    lexer=shlex.shlex(command,posix=True,punctuation_chars=';&|<>')
    lexer.whitespace_split=True;words=list(lexer)
    found=[i for i,w in enumerate(words) if w.endswith('test-intentions/read.py')]
    if len(found)!=1 or found[0]==0 or not Path(words[found[0]-1]).name.startswith('python'):
        raise ValueError('not_one_literal_reader_CLI')
    args=words[found[0]+1:]
    if not args or args.pop(0)!='search':raise ValueError('not_search')
    result={'query':[],'search_field':[],'mode':'or','file':None,'sort':'field-bm25-v1',
            'limit':8,'max_bytes':6000,'offset':0,'cursor':None}
    ignored={'--field','--ref'};i=0
    while i<len(args):
        value=args[i]
        if value in (';','&&','||','|','>','>>','<','<<') or value.isdigit() and i+1<len(args) and args[i+1] in ('>','>&','>>'):
            break
        if not value.startswith('--'):raise ValueError('unexpected_CLI_argument')
        key,equals,raw=value[2:].partition('=');key=key.replace('-','_')
        if not equals:
            i+=1
            if i>=len(args):raise ValueError('missing_option_value')
            raw=args[i]
        if '$' in raw or '`' in raw:raise ValueError('shell_expansion')
        if '--'+key.replace('_','-') in ignored:pass
        elif key not in result:raise ValueError('unknown_option_'+key)
        elif key in ('query','search_field'):result[key].append(raw)
        else:result[key]=int(raw) if key in ('limit','max_bytes','offset') else raw
        i+=1
    if result['mode'] not in ('or','and') or result['offset'] or any(not q for q in result['query']):
        raise ValueError('invalid_search_options')
    return result

def parse_batch(command,raw):
    """Map literal shell segments to a complete JSON output stream, without running it."""
    outer=shlex.split(command)
    if len(outer)>=3 and Path(outer[0]).name in ('bash','sh') and outer[1] in ('-c','-lc'):command=outer[2]
    if '\n' in command or command.lstrip().startswith(('for ','while ')):raise ValueError('compound_or_dynamic_shell')
    lexer=shlex.shlex(command,posix=True,punctuation_chars=';&|<>');lexer.whitespace_split=True
    segments=[[]]
    for word in lexer:
        if word in (';','&&','||'):segments.append([])
        else:segments[-1].append(word)
    readers=[s for s in segments if any(w.endswith('test-intentions/read.py') for w in s)]
    if len(readers)<2:raise ValueError('not_a_literal_batch')
    decoder=json.JSONDecoder();remaining=raw.strip();responses=[]
    try:
        while remaining:
            value,end=decoder.raw_decode(remaining);responses.append(value);remaining=remaining[end:].lstrip()
    except ValueError:raise ValueError('batch_output_not_complete_JSON_stream')
    if len(readers)!=len(responses):raise ValueError('batch_response_count_mismatch')
    values=[]
    for words,response in zip(readers,responses):
        try:args=parse(shlex.join(words))
        except ValueError:continue
        if isinstance(response,dict) and 'items' in response and 'error' not in response:values.append((args,response))
    if not values:raise ValueError('no_successful_batch_search_response')
    return values

def binding(args,files,extra,engine):
    payload={'version':engine.VERSION,'query':args['query'],'mode':args['mode'],'fields':args['search_field'],
             'file':args['file'],'sort':args['sort'],'limit':args['limit'],'max_bytes':args['max_bytes'],'files':files}
    parent=hashlib.sha256(engine.encoded(payload).encode()).hexdigest()
    return hashlib.sha256(engine.encoded({'parent':parent,'version':'maintenance-view-v1','extra':extra}).encode()).hexdigest()

def load_module(path,name):
    module=types.ModuleType(name);exec(compile(path.read_text(),str(path),'exec'),module.__dict__)
    return module

def compare_lists(left,right):
    if set(left)!=set(right) or len(left)!=len(set(left)):raise ValueError('Candidate universe differs')
    positions=[{v:i+1 for i,v in enumerate(x)} for x in (left,right)]
    result={'matches':len(left),'ordered_identical':left==right,
            'top1_changed':bool(left) and left[0]!=right[0],'cutoffs':{}}
    for k in KS:
        a,b=left[:k],right[:k];common=set(a)&set(b);union=set(a)|set(b)
        result['cutoffs'][str(k)]={'n':len(a),'common':len(common),'overlap':len(common)/len(a) if a else None,
            'ordered_identical':a==b,'same_position':sum(x==y for x,y in zip(a,b)),
            'mean_absolute_rank_shift_union':mean(abs(positions[0][v]-positions[1][v]) for v in union) if union else None}
    return result

def replay_base(job):
    run,base,queries=job;run=Path(run)
    roots={g:run/'execution-root/experiment-artifacts/b01'/g/base for g in ('B0','B1')}
    engines={g:load_module(p/'search_view.py',g) for g,p in roots.items()}
    pager=load_module(roots['B0']/'legacy_read.py','pager').page
    assert sha(roots['B0']/'.search.sqlite3')==sha(roots['B1']/'.search.sqlite3')
    docs,stats=engines['B0'].load_index(roots['B0'])
    with sqlite3.connect((roots['B0']/'.evidence.sqlite3').as_uri()+'?mode=ro',uri=True) as db:
        cards={i:{'card':json.loads(c),'intention':json.loads(t)} for i,c,t in db.execute('SELECT id,card,intention FROM tests')}
    files={g:{n:sha(p/n) for n in ('.evidence.sqlite3','.search.sqlite3','read.py','search_view.py')} for g,p in roots.items()}
    extra={g:{n:sha(p/n) for n in ('.maintenance.sqlite3','maintenance_view.py')} for g,p in roots.items()}
    results=[];validations=Counter();excluded=[]
    allowed=set(read(roots['B0']/'field-contract.json')['fields'])
    for query in queries:
        args=query['args'];ranked={g:[] for g in engines}
        if any(f not in allowed for f in args['search_field']):
            excluded.append({'key':query['key'],'reason':'invalid_field'});continue
        for doc in docs:
            if args['file'] and doc['path']!=args['file']:continue
            eligible,hits=engines['B0'].matches(doc,args['query'],args['mode'],args['search_field'])
            if not eligible:continue
            for g,engine in engines.items():
                score=engine.score(doc,args['query'],hits,stats,args['sort'],args['search_field'])
                ranked[g].append((doc,hits,score))
        for rows in ranked.values():rows.sort(key=lambda x:(-x[2],x[0]['id']))
        ids={g:[d['id'] for d,h,s in rows] for g,rows in ranked.items()}
        row={'key':query['key'],'base':base,'query':args['query'],'mode':args['mode'],
             'fields':args['search_field'],'file':args['file'],'source_groups':sorted({o['group'] for o in query['observations']}),
             'sources':[{k:o[k] for k in ('group','task_id','method','line')} for o in query['observations']],
             'observations':len(query['observations']),**compare_lists(ids['B0'],ids['B1'])}
        short={g:[engines[g].short_row(d,h,s,cards[d['id']]) for d,h,s in rows] for g,rows in ranked.items()}
        # Same response cap, cursor length and snippet policy as frozen B. Not a model call.
        pages={g:engines[g].search_page(rows,'0'*64,0,8,6000,pager) for g,rows in short.items()}
        row['default_first_page']={'B0_count':len(pages['B0']['items']),'B1_count':len(pages['B1']['items']),
            'ordered_identical':[r.get('id') for r in pages['B0']['items']]==[r.get('id') for r in pages['B1']['items']]}
        row['top8']={g:[{'id':r['id'],'score':r['score']} for r in short[g][:8]] for g in engines}
        # Validate against actual successful output, including continuation offsets.
        for observation in query['observations']:
            actual=observation['response'];source=observation['group'];original=observation['args']
            if actual is None:validations['no_parseable_response']+=1;continue
            try:
                b=binding(original,files[source],extra[source],engines[source])
                offset=engines[source].cursor_offset(original['cursor'],b) if original['cursor'] else 0
                got=engines[source].search_page(short[source],b,offset,original['limit'],original['max_bytes'],pager)
                assert got==actual,'Replayed output differs from logged response'
            except (ValueError,AssertionError) as error:
                raise ValueError(str((query['key'],observation['task_id'],observation['line'],error))) from error
            validations['exact_logged_response_match']+=1
        results.append(row)
    print(encoded({'base':base,'queries':len(results),'validation':dict(validations)}),flush=True)
    return results,dict(validations),excluded

def summarize(rows):
    nonempty=[r for r in rows if r['matches']];multi=[r for r in rows if r['matches']>1]
    result={'queries':len(rows),'empty':len(rows)-len(nonempty),'nonempty':len(nonempty),'multiple_results':len(multi),
       'top1_changed':sum(r['top1_changed'] for r in nonempty),
       'full_order_changed':sum(not r['ordered_identical'] for r in nonempty),
       'default_first_page_order_changed':sum(not r['default_first_page']['ordered_identical'] for r in nonempty),'cutoffs':{}}
    for k in KS:
        result['cutoffs'][str(k)]={}
        for label,chosen in [('all_nonempty',nonempty),('at_least_k',[r for r in rows if r['matches']>=k])]:
            values=[r['cutoffs'][str(k)] for r in chosen]
            result['cutoffs'][str(k)][label]={'queries':len(chosen),'mean_overlap':mean(v['overlap'] for v in values) if values else None,
                'mean_common_count':mean(v['common'] for v in values) if values else None,
                'ordered_changed':sum(not v['ordered_identical'] for v in values),
                'membership_changed':sum(v['common']!=v['n'] for v in values),
                'mean_absolute_rank_shift_union':mean(v['mean_absolute_rank_shift_union'] for v in values) if values else None}
    return result

def main(run=DEFAULT):
    output=run/'host-comparison/rank-audit-v2'
    if output.exists():raise ValueError('Use a fresh audit output')
    assert read(run/'completion.json')['status']=='COMPLETE'
    plan=read(run/'plan.json');bases={r['task_id']:r['base_sha'] for r in plan['targets']}
    inputs={};coverage=Counter();rejected=[];query_groups=Counter()
    for audit in read(run/'runtime-audit.json')['rows']:
        log=Path(audit['execution'])/'agent.jsonl';assert sha(log)==audit['agent_sha256']
        for number,line in enumerate(log.read_text().splitlines(),1):
            try:event=json.loads(line)
            except ValueError:continue
            item=event.get('item',{});command=item.get('command','')
            if event.get('type')!='item.completed' or item.get('type')!='command_execution' or 'read.py' not in command or 'search' not in command:continue
            coverage['search_containing_commands']+=1;query_groups[audit['group']]+=1
            try:
                if item.get('exit_code')!=0:raise ValueError('command_nonzero_exit')
                raw=item.get('aggregated_output','').strip()
                try:
                    args=parse(command)
                except ValueError as error:
                    if str(error)!='not_one_literal_reader_CLI':raise
                    values=parse_batch(command,raw);coverage['accepted_literal_batch_commands']+=1
                else:
                    try:response=json.loads(raw)
                    except ValueError:response=None
                    if response is not None and ('error' in response or 'items' not in response):raise ValueError('reader_error')
                    values=[(args,response)]
            except ValueError as error:
                coverage['excluded_'+str(error)]+=1
                rejected.append({'group':audit['group'],'task_id':audit['task_id'],'method':audit['method'],'line':number,'reason':str(error),'command':command})
                continue
            coverage['accepted_commands']+=1
            for args,response in values:
                if args['sort']!='field-bm25-v1':
                    coverage['excluded_nondefault_sort_invocation']+=1;continue
                coverage['accepted_query_invocations']+=1
                # Keep spelling and clause order: camel-case splitting precedes casefold.
                normalized={'base':bases[audit['task_id']],'query':args['query'],
                            'search_field':sorted(set(args['search_field'])),'mode':args['mode'],'file':args['file'],'sort':args['sort']}
                key=hashlib.sha256(encoded(normalized).encode()).hexdigest()
                if key not in inputs:inputs[key]={'key':key,'args':{**args,'query':normalized['query'],'search_field':normalized['search_field']},'base':normalized['base'],'observations':[]}
                inputs[key]['observations'].append({'group':audit['group'],'task_id':audit['task_id'],'method':audit['method'],'line':number,'args':args,'response':response})
    jobs={}
    for value in inputs.values():jobs.setdefault(value['base'],[]).append(value)
    output.mkdir();(output/'extraction.json').write_text(json.dumps({'coverage':dict(coverage),'commands_by_group':dict(query_groups),'unique_queries':len(inputs),'excluded':rejected},ensure_ascii=False,indent=2)+'\n')
    print(encoded({'stage':'EXTRACTED','coverage':dict(coverage),'unique_queries':len(inputs),'bases':len(jobs)}),flush=True)
    results=[];validations=Counter();excluded=[]
    with ProcessPoolExecutor(max_workers=3) as pool:
        for rows,counts,failures in pool.map(replay_base,[(str(run),b,q) for b,q in jobs.items()]):
            results.extend(rows);validations.update(counts);excluded.extend(failures)
    assert not excluded
    summary={'version':'b0-b1-fixed-query-rank-audit-v2','provider_requests':0,'labels_read':False,
        'program_sha256':sha(Path(__file__)),'runtime_audit_sha256':sha(run/'runtime-audit.json'),
        'coverage':dict(coverage),'commands_by_group':dict(query_groups),'unique_base_queries':len(results),
        'logged_response_verification':dict(validations),'overall':summarize(results),
        'common_to_both_group_queries':summarize([r for r in results if len(r['source_groups'])==2]),
        'by_query_source':{g:summarize([r for r in results if g in r['source_groups']]) for g in ('B0','B1')},
        'per_base':{b:summarize([r for r in results if r['base']==b]) for b in jobs},
        'interpretation':'Same literal query, base, filters and corpus; only scoring weights change. Deduplicated by base+query clauses+fields+mode+file; cursors and display limits removed from ranking identity. Top20/100 are offline ranking cutoffs, not observed first-page exposure.'}
    (output/'queries.json').write_text(json.dumps(results,ensure_ascii=False,indent=2)+'\n')
    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    print(encoded({'status':'COMPLETE','output':str(output),'overall':summary['overall'],'validation':dict(validations)}),flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--run',type=Path,default=DEFAULT)
    main(parser.parse_args().run)
