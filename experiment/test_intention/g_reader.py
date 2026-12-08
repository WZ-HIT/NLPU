"""G's compact menu and on-demand TI/tree/committed-neighbor reader."""
import sys
sys.dont_write_bytecode=True

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3

if __package__:
    from . import static_ti_reader as base
    from . import g_search
else:
    import static_reader as base
    import g_search

PAGE1_FIELDS = ('identity', 'path', 'owner', 'dependencies',
                'facts.calls', 'facts.assignments', 'facts.assertions',
                'facts.conditions', 'facts.mock', 'facts.parameters')
PAGE2_FIELDS = ('inputs', 'operations', 'environment_mock',
                'maintenance.annotations', 'maintenance.inheritance',
                'maintenance.context_calls', 'maintenance.imports', 'maintenance.guards',
                'location', 'evidence', 'uncertainties', 'extraction')


def iteration(root):
    spec = importlib.util.spec_from_file_location('_g_frozen_iteration',root/'iteration_engine.py')
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0,str(root))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


def tree(root,identity):
    path = (root/'.trees.sqlite3').resolve()
    with sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True) as db:
        row = db.execute('SELECT offset,length,sha256 FROM trees WHERE id=?',(identity,)).fetchone()
    if row is None:
        raise ValueError('Unknown tree ID')
    with (root/'trees.jsonl').open('rb') as stream:
        stream.seek(row[0]); raw=stream.read(row[1])
    if hashlib.sha256(raw).hexdigest()!=row[2]:
        raise ValueError('Tree checksum mismatch')
    return json.loads(raw)


def menu(root,db,identity):
    base.load(db,identity)
    count,status = None,'unavailable'
    path = root/'.dynamic.sqlite3'
    if path.is_file():
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as shared:
            status, = shared.execute('SELECT status FROM methods WHERE id=?',(identity,)).fetchone()
            if status=='complete':
                count, = shared.execute('''SELECT COUNT(DISTINCT b.test_id)
                    FROM coverage a JOIN coverage b ON a.function=b.function
                    JOIN methods m ON m.id=b.test_id AND m.status='complete'
                    WHERE a.test_id=? AND b.test_id!=? AND a.depth<=2 AND b.depth<=2''',(identity,identity)).fetchone()
    return {'test':identity,'test intention':{'page1':list(PAGE1_FIELDS),
                                             'page2':list(PAGE2_FIELDS),
                                             'read':'match TEST_ID --ref /FIELD_PATH'},
            'shared':{'count':count,'status':status,'read':'iteration.py neighbors --directory PLAN'},
            'call tree':{'depth':2,
                                   'levels':'test (0) -> direct callees (1) -> their callees (2)',
                                   'read':'tree '+identity}}


def compact_search(db,rows):
    result=[]
    for row in rows:
        hit=row['matches'][0]
        value=db.execute('SELECT text FROM search WHERE test_id=? AND field=? AND ref=? LIMIT 1',
                         (row['identity'],hit['field'],hit['ref'])).fetchone()
        text=' '.join(value[0].split()) if value else ''
        position=min((text.casefold().find(q) for q in hit['clauses'] if q in text.casefold()),default=0)
        start=max(0,position-35)
        result.append({'identity':row['identity'],'score':row['score'],
                       'fields':sorted({m['field'] for m in row['matches']}),
                       'snippet':text[start:start+120], 'menu':'menu '+row['identity']})
    return result


def main(argv=None,root=None):
    sys.dont_write_bytecode=True
    root=Path(root) if root else Path(__file__).resolve().parent
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=('search','menu','show','tree','match','files','shared','neighbors'))
    p.add_argument('id',nargs='?'); p.add_argument('--page',type=int,choices=(1,2),default=1)
    p.add_argument('--query',action='append',default=[]); p.add_argument('--search-field',action='append',default=[])
    p.add_argument('--mode',choices=('or','and'),default='or')
    p.add_argument('--sort',choices=base.search_engine.SORTS,default='field-bm25-v1')
    p.add_argument('--file'); p.add_argument('--ref'); p.add_argument('--details',action='store_true')
    p.add_argument('--with',dest='other'); p.add_argument('--directory',type=Path)
    p.add_argument('--offset',type=int,default=0); p.add_argument('--limit',type=int)
    args=p.parse_args(argv)
    limit=args.limit if args.limit is not None else (100 if args.command=='search' else 20)
    try:
        if args.offset<0 or limit<1:
            raise ValueError('Positive limit and nonnegative offset required')
        with base.connect(root) as db:
            if args.command=='menu':
                value=menu(root,db,args.id)
            elif args.command=='show':
                value=base.split(base.load(db,args.id),args.page)
            elif args.command=='tree':
                base.load(db,args.id); value=tree(root,args.id)
            elif args.command=='match':
                value=base.load(db,args.id)
                if not args.ref or not args.ref.startswith('/'):
                    raise ValueError('match requires a JSON pointer --ref')
                for part in args.ref[1:].split('/'):
                    part=part.replace('~1','/').replace('~0','~')
                    value=value[int(part)] if isinstance(value,list) else value[part]
                value={'identity':args.id,'ref':args.ref,'value':value}
            elif args.command in {'neighbors','shared'}:
                if not args.directory:
                    raise ValueError('Use --directory PLAN; commit first-round seeds before reading neighbors')
                engine=iteration(root)
                if args.command=='shared' and args.other:
                    engine.witness_allowed(args.directory,root,args.id,args.other)
                    relation=base.shared(root,args.id,args.other)
                    rows=relation.pop('items'); end=args.offset+limit
                    value={**relation,'items':rows[args.offset:end],'total':len(rows),
                           'next_offset':end if end<len(rows) else None}
                elif args.id or args.other:
                    raise ValueError('Use neighbors without a test ID; individual expansion is disabled')
                else:
                    value=engine.neighbors(args.directory,root,args.offset,limit)
            else:
                if args.command=='search':
                    rows=g_search.search(db,args.query,args.mode,args.search_field,args.file,args.sort)
                    if not args.details:
                        rows=compact_search(db,rows)
                else:
                    rows=[{'path':path,'tests':count} for path,count in db.execute('SELECT path,COUNT(*) FROM tests GROUP BY path ORDER BY path')]
                end=args.offset+limit
                value={'items':rows[args.offset:end],'total':len(rows),'next_offset':end if end<len(rows) else None}
        print(base.encoded(value))
        return 0
    except (ValueError,OSError,KeyError,TypeError,IndexError,sqlite3.Error) as error:
        print(base.encoded({'error':type(error).__name__,'message':str(error)}))
        return 2


if __name__=='__main__':
    sys.exit(main())
