"""Actual sandbox probe for E/F and E's passive counter; no model/credentials."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile


def inside(group, method, planning):
    sys.dont_write_bytecode = True
    sys.path.insert(0,'/run/sdd-public')
    from probe import probe
    result = probe(method,planning); assert result['pass'],result
    assert not Path('/run/secrets/deepseek-api-key').exists()
    root = Path('/workspace/test-intentions'); sys.path.insert(0,str(root))
    main = runpy.run_path(str(root/'read.py'))['main']
    import ti_usage
    mode = {'E':'paged','F':'full','E2':'paged','F2':'full'}[group]
    assert json.loads((root/'manifest.json').read_text())['reading_mode']==mode
    with sqlite3.connect((root/'.ti.sqlite3').as_uri()+'?mode=ro',uri=True) as db:
        identity, raw = db.execute('SELECT id,record FROM tests ORDER BY id LIMIT 1').fetchone()
    def call(args):
        output=io.StringIO()
        with redirect_stdout(output):code=main(args,root=root)
        assert code==0,output.getvalue()
        return json.loads(output.getvalue())
    with tempfile.TemporaryDirectory(prefix='.ti-counter-probe-',dir=planning) as directory:
        ti_usage.initialize(directory)
        if mode=='paged':
            first = call(['show',identity,'--usage-directory',directory])
            second = call(['show',identity,'--page','2','--usage-directory',directory])
            call(['show',identity,'--page','2','--usage-directory',directory])
            assert {**first,**second}==json.loads(raw)
            assert ti_usage.summary(directory)['page2_expansions']==2
            assert ti_usage.summary(directory)['distinct_tests']==1
        else:
            assert call(['show',identity,'--usage-directory',directory])==json.loads(raw)
            assert ti_usage.summary(directory)['page2_expansions']==0
        assert call(['source',identity])['items']
        assert call(['shared',identity])['status']
        found = call(['search','--query',identity,'--search-field','identity','--limit','1'])
        assert found['items'][0]['identity']==identity
        assert found['items'][0]['score']>0
    try:(root/'forbidden-write').write_text('bad')
    except OSError:pass
    else:raise AssertionError('TI material writable')
    result.update(group=group,reading_mode=mode,page2_counter=mode=='paged',readonly=True,
                  model_requests=0,model_credentials=False)
    print(json.dumps(result))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--inside',action='store_true')
    parser.add_argument('--group');parser.add_argument('--method');parser.add_argument('--planning')
    args=parser.parse_args();inside(args.group,args.method,args.planning)
