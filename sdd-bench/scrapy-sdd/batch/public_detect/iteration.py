"""G's atomic iteration snapshots and single, frozen seed-neighbor pool (stdlib)."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

if __package__:
    from . import contract
else:
    import contract

VERSION = 'g-iteration-v1'
FORMAT = 'g-menu-iteration-v1'
REMINDER = '检查待调查规模，及时提交已完成轮次'


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def fingerprint(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def safe_root(directory):
    directory = Path(directory).absolute()
    root = directory/'.g-iteration'
    if any(p.is_symlink() for p in [root,directory,*directory.parents]):
        raise ValueError('UNSAFE_ITERATION_DIRECTORY')
    return root


def connect(material, name):
    path = Path(material)/name
    if path.is_symlink() or not path.is_file():
        raise ValueError('UNSAFE_MATERIAL_DATABASE')
    return sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True)


def material_info(material):
    value = json.loads((Path(material)/'manifest.json').read_text())
    if value.get('representation_format') != FORMAT:
        raise ValueError('G_MATERIAL_REQUIRED')
    return value


def make_context(material,task_id,method,session_id,workspace_sha256,task_sha256):
    info = material_info(material)
    if info.get('iteration_sha256') != fingerprint(__file__):
        raise ValueError('G_ITERATION_IMPLEMENTATION_CHANGED')
    return {'version':VERSION,'task_id':task_id,'method':method,'session_id':session_id,
            'base_sha':info['base_sha'],'material_sha256':fingerprint(Path(material)/'manifest.json'),
            'workspace_sha256':workspace_sha256,'task_sha256':task_sha256,
            'iteration_sha256':fingerprint(__file__)}


def initialize(directory,context):
    root = safe_root(directory)
    path = root/'context.json'
    if path.exists():
        if path.is_symlink() or json.loads(path.read_text()) != context:
            raise ValueError('SESSION_CONTEXT_CHANGED')
    else:
        contract.atomic_json(path,context)
    return context


def context_for(directory,material,expected=None):
    path = safe_root(directory)/'context.json'
    if path.is_symlink():
        raise ValueError('UNSAFE_CONTEXT')
    context = json.loads(path.read_text())
    info = material_info(material)
    if (context.get('version') != VERSION or context.get('base_sha') != info['base_sha'] or
            context.get('material_sha256') != fingerprint(Path(material)/'manifest.json') or
            context.get('iteration_sha256') != fingerprint(__file__) or
            (expected is not None and context != expected)):
        raise ValueError('SESSION_CONTEXT_CHANGED')
    return context


def identities(material):
    with connect(material,'.ti.sqlite3') as db:
        return {row[0] for row in db.execute('SELECT id FROM tests')}


def frozen_pool(material,seeds):
    """Aggregate distinct functions and seeds; never sum witness row counts."""
    combined = defaultdict(lambda: {'functions':set(),'seeds':set(),'frequency':None})
    statuses = {}
    if not (Path(material)/'.dynamic.sqlite3').exists():
        return {'seeds':seeds,'seed_statuses':{s:'unavailable' for s in seeds},'items':[]}
    with connect(material,'.dynamic.sqlite3') as db:
        for seed in seeds:
            row = db.execute('SELECT status FROM methods WHERE id=?',(seed,)).fetchone()
            statuses[seed] = row[0] if row else 'unavailable'
            if statuses[seed] != 'complete':
                continue
            for target,function,frequency in db.execute('''SELECT b.test_id,a.function,f.tests
                FROM coverage a JOIN coverage b ON a.function=b.function
                JOIN methods m ON m.id=b.test_id AND m.status='complete'
                JOIN frequencies f ON f.function=a.function
                WHERE a.test_id=? AND a.depth<=2 AND b.depth<=2 AND b.test_id!=?''',(seed,seed)):
                if target in seeds:
                    continue
                item = combined[target]
                item['functions'].add(function); item['seeds'].add(seed)
                item['frequency'] = min(frequency,item['frequency']) if item['frequency'] is not None else frequency
    items = [{'identity':identity,'shared_functions':len(item['functions']),
              'matched_seed_count':len(item['seeds']),'seeds':sorted(item['seeds']),
              'rarest_function_test_count':item['frequency']} for identity,item in combined.items()]
    items.sort(key=lambda r:(r['rarest_function_test_count'],-r['shared_functions'],r['identity']))
    return {'seeds':seeds,'seed_statuses':statuses,'items':items}


def draft_for(records):
    return {'candidates':[{'path':identity.split('::',1)[0],'symbols':[identity.split('::',1)[1]],
                           'reason':record['reason']}
                          for identity,record in sorted(records.items()) if record['state']=='selected']}


def verify_snapshot(value,context,allowed,pool_sha=None):
    payload = value['payload']
    if value['sha256'] != digest(payload) or payload['context'] != context:
        raise ValueError('INVALID_SNAPSHOT_CHECKSUM_OR_CONTEXT')
    state,pool = payload['state'],payload['pool']
    seeds = pool['seeds']
    if not isinstance(seeds,list) or not 1<=len(seeds)<=5 or len(set(seeds))!=len(seeds) or not set(seeds)<=allowed:
        raise ValueError('INVALID_SEEDS')
    if payload['pool_sha256'] != digest(pool) or (pool_sha and pool_sha!=payload['pool_sha256']):
        raise ValueError('POOL_CHANGED')
    neighbors = [r['identity'] for r in pool['items']]
    if len(set(neighbors))!=len(neighbors) or not set(neighbors)<=allowed or set(neighbors)&set(seeds):
        raise ValueError('INVALID_NEIGHBOR_POOL')
    if state['round'] < 1 or not isinstance(state['records'],dict):
        raise ValueError('INVALID_ROUND')
    for identity,record in state['records'].items():
        if identity not in allowed or set(record)!= {'state','reason'} or record['state'] not in {'selected','excluded','pending'} or not isinstance(record['reason'],str) or not 1<=len(record['reason'])<=500:
            raise ValueError('INVALID_METHOD_JUDGMENT')
    pending = state['pending']
    if (not isinstance(pending,list) or len(set(pending))!=len(pending) or not set(pending)<=allowed or
            any(identity not in pending for identity,r in state['records'].items() if r['state']=='pending') or
            any(identity in state['records'] and state['records'][identity]['state']!='pending' for identity in pending)):
        raise ValueError('INVALID_PENDING_STATE')
    if state['draft'] != draft_for(state['records']) or contract.structure(state['draft'],'testcase-v1'):
        raise ValueError('INVALID_CANDIDATE_CONTRACT')
    if type(state['more_leads']) is not bool or type(state['converged']) is not bool or (state['converged'] and (pending or state['more_leads'])):
        raise ValueError('FALSE_CONVERGENCE')
    return payload


def load(directory,material,expected=None,recovery=False):
    context = context_for(directory,material,expected)
    root = safe_root(directory)
    head = root/'head.json'
    if not head.exists():
        return context,None,None
    if head.is_symlink():
        raise ValueError('UNSAFE_HEAD')
    index = json.loads(head.read_text())
    if index['context_sha256'] != digest(context) or not index['commits']:
        raise ValueError('INVALID_COMMIT_INDEX')
    allowed = identities(material)
    commits = index['commits']
    for number,entry in enumerate(commits,1):
        if entry['round'] != number or entry['file'] != f'round-{number:06d}.json':
            raise ValueError('INVALID_COMMIT_INDEX')
    errors = []
    for entry in reversed(commits):
        try:
            path = root/entry['file']
            if path.is_symlink():
                raise ValueError('UNSAFE_SNAPSHOT')
            value = json.loads(path.read_text())
            payload = verify_snapshot(value,context,allowed,index['pool_sha256'])
            if value['sha256'] != entry['sha256'] or payload['state']['round']!=entry['round']:
                raise ValueError('SNAPSHOT_INDEX_MISMATCH')
            return context,payload,{'sha256':value['sha256'],'file':entry['file'],
                                    'index':index,'skipped_invalid':errors}
        except (OSError,ValueError,KeyError,TypeError) as error:
            if not recovery:
                raise
            errors.append({'round':entry['round'],'error':type(error).__name__})
    raise ValueError('NO_VALID_COMMITTED_SNAPSHOT')


def commit(directory,material,change):
    root = safe_root(directory)
    root.mkdir(parents=True,exist_ok=True)
    lock = root/'commit.lock'
    if lock.is_symlink():
        raise ValueError('UNSAFE_LOCK')
    with lock.open('a') as stream:
        fcntl.flock(stream,fcntl.LOCK_EX)
        context,previous,reference = load(directory,material)
        if (root/'delivery.json').exists():
            raise ValueError('ALREADY_FINALIZED')
        allowed = identities(material)
        number = previous['state']['round']+1 if previous else 1
        permitted = {'round','seeds','upsert','enqueue','more_leads','converged'}
        if not isinstance(change,dict) or set(change)-permitted or type(change.get('round')) is not int or change['round']!=number:
            raise ValueError('EXPECTED_NEXT_ROUND_'+str(number))
        if previous:
            if 'seeds' in change:
                raise ValueError('SEEDS_ALREADY_FROZEN')
            pool = previous['pool']
            records = dict(previous['state']['records'])
            pending = set(previous['state']['pending'])
        else:
            seeds = change.get('seeds')
            if not isinstance(seeds,list) or any(not isinstance(s,str) for s in seeds) or not 1<=len(seeds)<=5 or len(set(seeds))!=len(seeds) or not set(seeds)<=allowed:
                raise ValueError('SEEDS_REQUIRE_1_TO_5_BASE_TESTS')
            pool = frozen_pool(material,sorted(seeds))
            records,pending = {},set(seeds)
        enqueue = change.get('enqueue',[])
        updates = change.get('upsert',[])
        if not isinstance(enqueue,list) or any(not isinstance(s,str) for s in enqueue) or not set(enqueue)<=allowed:
            raise ValueError('INVALID_QUEUE')
        pending.update(enqueue)
        if not isinstance(updates,list):
            raise ValueError('INVALID_METHOD_UPDATES')
        updated = set()
        for record in updates:
            if not isinstance(record,dict) or set(record)!={'id','state','reason'} or not isinstance(record['id'],str) or record['id'] in updated:
                raise ValueError('INVALID_OR_DUPLICATE_METHOD_UPDATE')
            identity = record['id']; updated.add(identity)
            if identity not in allowed or record['state'] not in {'selected','excluded','pending'} or not isinstance(record['reason'],str) or not 1<=len(record['reason'])<=500:
                raise ValueError('INVALID_METHOD_JUDGMENT')
            records[identity] = {k:record[k] for k in ['state','reason']}
            if record['state']=='pending':
                pending.add(identity)
            else:
                pending.discard(identity)
        state = {'round':number,'records':records,'pending':sorted(pending),
                 'more_leads':change.get('more_leads',True),'converged':change.get('converged',False),
                 'draft':draft_for(records)}
        payload = {'context':context,'state':state,'pool':pool,'pool_sha256':digest(pool),
                   'committed_at':datetime.now(timezone.utc).isoformat()}
        value = {'sha256':digest(payload),'payload':payload}
        verify_snapshot(value,context,allowed)
        # The atomic head replacement is the commit point. Orphan round files
        # left by interruption are never recovered without a head entry.
        filename = f'round-{number:06d}.json'
        contract.atomic_json(root/filename,value)
        commits = reference['index']['commits'] if reference else []
        index = {'context_sha256':digest(context),'pool_sha256':payload['pool_sha256'],
                 'commits':commits+[{'round':number,'file':filename,'sha256':value['sha256']}]}
        contract.atomic_json(root/'head.json',index)
        return {'round':number,'confirmed':len(state['draft']['candidates']),
                'pending':len(pending),'snapshot':value['sha256']}


def neighbors(directory,material,offset=0,limit=20):
    _,payload,_ = load(directory,material)
    if payload is None:
        raise ValueError('COMMIT_SEEDS_FIRST')
    if offset<0 or limit<1:
        raise ValueError('INVALID_PAGE')
    items = payload['pool']['items']; end = min(offset+limit,len(items))
    return {'items':items[offset:end],'total':len(items),'next_offset':end if end<len(items) else None,
            'seed_statuses':payload['pool']['seed_statuses']}


def witness_allowed(directory,material,seed,other):
    _,payload,_ = load(directory,material)
    if payload is None or seed not in payload['pool']['seeds'] or not any(
            r['identity']==other and seed in r['seeds'] for r in payload['pool']['items']):
        raise ValueError('ONLY_FROZEN_SEED_NEIGHBOR_PATHS')


def status(directory,material):
    _,payload,reference = load(directory,material)
    if payload is None:
        return {'round':0,'seed_count':0,'confirmed':0,'pending':0,'pool_total':0}
    state = payload['state']
    return {'round':state['round'],'seed_count':len(payload['pool']['seeds']),
            'confirmed':len(state['draft']['candidates']),'pending':len(state['pending']),
            'pool_total':len(payload['pool']['items']), 'converged':state['converged'],
            'pool_not_judged':sum(r['identity'] not in state['records'] for r in payload['pool']['items']),
            'snapshot':reference['sha256']}


def finalize(directory,material):
    context,payload,reference = load(directory,material)
    if payload is None or not payload['state']['converged']:
        raise ValueError('NOT_CONVERGED')
    draft = payload['state']['draft']
    contract.atomic_json(Path(directory)/'detection-draft.json',draft)
    contract.atomic_json(safe_root(directory)/'delivery.json',
                         {'status':'NORMAL','context_sha256':digest(context),'snapshot':reference['sha256']})
    return {'status':'NORMAL','round':payload['state']['round'],'confirmed':len(draft['candidates']),
            'snapshot':reference['sha256']}


def budget_exhausted(log):
    """Only a terminal runtime event, never text inside a shell/tool response."""
    terminal = None
    if Path(log).is_symlink() or not Path(log).is_file():
        return False
    for line in Path(log).read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event,dict) and event.get('type') in {'turn.failed','turn.completed'}:
            terminal = event
    return bool(terminal and terminal['type']=='turn.failed' and
                isinstance(terminal.get('error'),dict) and
                isinstance(terminal['error'].get('message'),str) and
                terminal['error'].get('message','').strip().rstrip('.').casefold()==
                'shared rollout token budget exhausted')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=('commit','neighbors','status','finalize'))
    p.add_argument('--directory',type=Path,required=True)
    p.add_argument('--material',type=Path,default=Path('/workspace/test-intentions'))
    p.add_argument('--offset',type=int,default=0); p.add_argument('--limit',type=int,default=20)
    args = p.parse_args(argv)
    try:
        if args.command=='commit':
            result = commit(args.directory,args.material,json.load(sys.stdin))
        elif args.command=='neighbors':
            result = neighbors(args.directory,args.material,args.offset,args.limit)
        else:
            result = globals()[args.command](args.directory,args.material)
        print(json.dumps(result,ensure_ascii=False,separators=(',',':')))
        return 0
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error) as error:
        print(json.dumps({'error':type(error).__name__,'message':str(error)},ensure_ascii=False))
        return 2


if __name__=='__main__':
    sys.exit(main())
