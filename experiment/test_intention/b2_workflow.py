"""Durable authorized preparation and one formal B2 attempt per target."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import threading
import traceback
from . import b2_experiment as g

USER_REQUEST = '请你用拟合后的权重，重新进行B2组实验；你最开始是对的，请按照这个版本开展B2（Scrapy留出权重，仅其他三个仓库拟合）'


def parallel_preflights(output):
    root, bench = g.first30.execution_environment(output)
    from batch import rounds, compose_preflight
    plan = g.full.read(output / 'plan.json')
    compiled = {}
    for group in g.GROUPS:
        value = rounds.compile_round(root / plan['configs'][group], g.ROUND_LABEL, root=root)
        compiled[value['prepared_id']] = (group, value)
    original, run = rounds.run_preflight, compose_preflight._run
    locks = {m + '-' + s: threading.Lock() for m in g.full.METHODS for s in ('detect', 'update')}
    held = threading.local()
    finished, done, mutex = set(), [], threading.Lock()

    def scheduled(argv, **kwargs):
        profile = argv[argv.index('--profile') + 1] if '--profile' in argv else None
        action = 'up' if 'up' in argv else 'down' if 'down' in argv else None
        if profile and action == 'up':
            locks[profile].acquire()
            held.profile = profile
        try:
            return run(argv, **kwargs)
        finally:
            if profile and action == 'down' and getattr(held, 'profile', None) == profile:
                held.profile = None
                locks[profile].release()

    compose_preflight._run = scheduled

    def prepare_all(**kwargs):
        directory = kwargs['task'].parent
        if directory not in finished:
            group, value = compiled[directory.parent.name]

            def one(task):
                source, _, ref = value['owners'][task.name]
                assert g.first30.sha(task / 'task.json') == source['task_manifest']['sha256']
                record = next(x for x in value['source_records'] if x['source'] == ref)
                if not (task / 'isolation-audit.json').exists():
                    rounds.run_audit(task=task, plan_path=record['plan_path'], bench=bench, repository_root=root)
                if not (task / 'preflight-summary.json').exists():
                    summary = original(task=task, bench=bench, repository_root=root, run_id=kwargs['run_id'])
                else:
                    summary = g.full.read(task / 'preflight-summary.json')
                assert summary['runtime_preflight_status'] == 'READY' and summary['model_request_sent'] is False
                with mutex:
                    done.append({'group': group, 'task_id': task.name})
                    g.full.write(output / 'generic-preflight-progress.json', {'completed': len(done), 'expected': 30,
                                 'tasks': done, 'provider_requests': 0})
                    print({'B2_preflight_PRs': len(done), 'expected': 30}, flush=True)
                return summary

            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(one, sorted(directory.iterdir())))
            finished.add(directory)
        return g.full.read(kwargs['task'] / 'preflight-summary.json')

    rounds.run_preflight = prepare_all
    return lambda: (setattr(rounds, 'run_preflight', original), setattr(compose_preflight, '_run', run))


def workflow(output):
    g.configure(output)
    if g.PROJECT.resolve() != (output / 'execution-root').resolve():
        raise ValueError('Use frozen B2 root')
    if (output / 'ledger.sqlite3').exists():
        raise ValueError('Existing formal journal; inspect rather than retry')
    with (output / 'supervisor.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fields = Path(f'/proc/{os.getpid()}/stat').read_text().split(') ', 1)[1].split()

        def process(mode):
            g.full.write(output / 'workflow-process.json', {'pid': os.getpid(), 'start_ticks': fields[19],
                         'mode': mode, 'at': g.full.now()})

        process('AUTHORIZED_B2_PREPARING')
        try:
            refs = g.full.read(output / 'prepared-groups.json') if (output / 'prepared-groups.json').exists() else {}
            if set(refs) != {'B2'}:
                restore = parallel_preflights(output)
                try:
                    g.prepare(output)
                finally:
                    restore()
            if not (output / 'offline-acceptance.json').exists():
                g.acceptance(output)
            key = Path.home() / '.config/sdd-bench/deepseek-api-key'
            if not key.is_file() or key.is_symlink() or key.stat().st_size == 0:
                raise ValueError('Runtime credentials unavailable')
            auth = g.full.read(output / 'authorization.json')
            auth.update(status='AUTHORIZED_BY_USER', formal_execution_authorized=True,
                        authorized_at=g.full.now(), plan_sha256=g.first30.sha(output / 'plan.json'),
                        user_instruction=USER_REQUEST,
                        scope='B2 only; 30 PR x three SDD; Scrapy-held-out fitted scoring weights; frozen B workflow; no shared expansion; existing balance; no topup or retries')
            g.full.write(output / 'authorization.json', auth)
            process('AUTHORIZED_FORMAL_B2')
            g.run(output)
        except BaseException as error:
            g.progress(output, 'STOPPED_INSPECT_REQUIRED', error=str(error))
            g.full.write(output / 'controller-exit.json', {'status': 'FAILED', 'error': str(error), 'at': g.full.now()})
            traceback.print_exc()
            raise
        else:
            g.full.write(output / 'controller-exit.json', {'status': 'COMPLETE', 'at': g.full.now()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=g.OUTPUT)
    workflow(parser.parse_args().output)
