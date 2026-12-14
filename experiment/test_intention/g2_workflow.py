"""Authorized G2 workflow: fresh preparation, offline gate, one formal attempt."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import threading
import traceback
from . import g2_experiment as g

def parallel_preflights(output):
    """Pipeline host preflights without allowing shared Docker subnets to overlap."""
    root,bench=g.first30.execution_environment(output)
    from batch import rounds,compose_preflight
    compiled=rounds.compile_round(root/ g.full.read(output/'plan.json')['configs']['G2'],g.ROUND,root=root)
    original=rounds.run_preflight
    run=compose_preflight._run
    locks={m+'-'+s:threading.Lock() for m in g.full.METHODS for s in ('detect','update')}
    held=threading.local()
    def scheduled(argv,**kwargs):
        profile=argv[argv.index('--profile')+1] if '--profile' in argv else None
        action='up' if 'up' in argv else 'down' if 'down' in argv else None
        if profile and action=='up':
            locks[profile].acquire();held.profile=profile
        try:return run(argv,**kwargs)
        finally:
            if action=='down' and getattr(held,'profile',None)==profile and profile:
                held.profile=None;locks[profile].release()
    compose_preflight._run=scheduled
    completed=False
    mutex=threading.Lock();done=[]
    def prepare_all(**kwargs):
        nonlocal completed
        if not completed:
            directory=kwargs['task'].parent
            def one(task):
                source,_,ref=compiled['owners'][task.name]
                assert g.sha(task/'task.json')==source['task_manifest']['sha256']
                record=next(x for x in compiled['source_records'] if x['source']==ref)
                if not (task/'isolation-audit.json').exists():
                    rounds.run_audit(task=task,plan_path=record['plan_path'],bench=bench,repository_root=root)
                if not (task/'preflight-summary.json').exists():
                    summary=original(task=task,bench=bench,repository_root=root,run_id=kwargs['run_id'])
                else:summary=g.full.read(task/'preflight-summary.json')
                assert summary['runtime_preflight_status']=='READY'
                assert summary['model_request_sent'] is False
                with mutex:
                    done.append(task.name)
                    g.full.write(output/'generic-preflight-progress.json',{'completed':len(done),'expected':30,'tasks':done,'provider_requests':0})
                    print({'generic_preflights':len(done),'expected':30},flush=True)
                return summary
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(one,sorted(directory.iterdir())))
            completed=True
        return g.full.read(kwargs['task']/'preflight-summary.json')
    rounds.run_preflight=prepare_all
    return lambda:(setattr(rounds,'run_preflight',original),setattr(compose_preflight,'_run',run))

def workflow(output):
    g.configure(output)
    if g.PROJECT.resolve()!=(output/'execution-root').resolve():raise ValueError('Use frozen G2 execution-root')
    if (output/'ledger.sqlite3').exists():raise ValueError('Existing formal ledger: inspect; never retry automatically')
    with (output/'supervisor.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        fields=Path(f'/proc/{os.getpid()}/stat').read_text().split(') ',1)[1].split()
        def process(mode):
            g.full.write(output/'workflow-process.json',{'pid':os.getpid(),'start_ticks':fields[19],
                         'mode':mode,'started_at':g.full.now()})
        process('AUTHORIZED_G2_PREPARING')
        try:
            if not (output/'prepared-groups.json').exists():
                restore=parallel_preflights(output)
                try:g.prepare(output)
                finally:restore()
            if not (output/'offline-acceptance.json').exists():g.acceptance(output)
            auth=g.full.read(output/'authorization.json')
            auth.update(status='AUTHORIZED_BY_USER',formal_execution_authorized=True,
                authorized_at=g.full.now(),plan_sha256=g.sha(output/'plan.json'),
                user_instruction='search搜索结果默认返回测试数改为20重跑g2',
                scope='G2: original 30 PR x three SDD; change search default to 20; frozen plan; existing balance; no topup or retries; sdd-results monitoring')
            g.full.write(output/'authorization.json',auth)
            process('AUTHORIZED_FORMAL_G2')
            g.run(output)
        except BaseException as error:
            g.progress(output,'STOPPED_INSPECT_REQUIRED',error=str(error))
            g.full.write(output/'controller-exit.json',{'status':'FAILED','error':str(error),'at':g.full.now()})
            traceback.print_exc();raise
        else:g.full.write(output/'controller-exit.json',{'status':'COMPLETE','at':g.full.now()})

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',type=Path,default=g.OUTPUT)
    workflow(p.parse_args().output)
