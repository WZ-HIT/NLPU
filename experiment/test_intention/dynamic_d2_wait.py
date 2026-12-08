"""Wait for Docker create to recover, then resume D2 preparation once, never retry models.

Standalone host controller. It does not restart Docker or change Agent inputs.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')
    temporary.replace(path)


def now():
    return datetime.now(timezone.utc).isoformat()


def safe_to_resume(output):
    plan = read(output/'plan.json'); auth = read(output/'authorization.json')
    lock = read(output/'execution-lock.json')
    if (auth.get('groups') != ['D2'] or auth.get('target_limit') != 90 or
            auth.get('budget_policy') != 'existing_balance_no_topup' or
            auth.get('retries_allowed') is not False or auth.get('topup_allowed') is not False or
            plan.get('groups') != ['D2'] or len(plan['targets']) != 90 or
            sha(output/'plan.json') != auth.get('plan_sha256') or
            sha(output/'plan.json') != lock.get('plan_sha256')):
        raise ValueError('D2_AUTHORIZATION_OR_PLAN_CHANGED')
    if (output/'terminal.json').exists() or (output/'completion.json').exists():
        raise ValueError('FORMAL_OUTCOMES_ALREADY_EXIST_NO_RESUME')
    path = output/'ledger.sqlite3'
    if path.exists():
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True) as db:
            if db.execute('SELECT COUNT(*) FROM targets').fetchone()[0]:
                raise ValueError('FORMAL_JOURNAL_NOT_EMPTY_NO_AUTOMATIC_RETRY')
    return plan


class Docker(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect('/var/run/docker.sock')


def runtime_ready(image, identity):
    """A named, never-started neutral container; clean up only our own label/name."""
    connection = Docker('localhost', timeout=5)
    path = '/v1.47/containers/'+identity
    try:
        connection.request('GET', path+'/json'); response = connection.getresponse()
        data = response.read()
        if response.status == 200:
            container = json.loads(data)
            if container['Config'].get('Labels', {}).get('nlpu.experiment') != 'D2-runtime-recovery':
                raise ValueError('NEUTRAL_PROBE_NAME_CONFLICT')
            if container['State']['Running']:
                raise ValueError('NEUTRAL_PROBE_UNEXPECTEDLY_RUNNING')
            connection.request('DELETE', path); result = connection.getresponse(); result.read()
            if result.status != 204:
                return False, 'NEUTRAL_CLEANUP_FAILED'
        elif response.status != 404:
            return False, 'DOCKER_INSPECT_HTTP_'+str(response.status)
        body = json.dumps({'Image':image, 'Entrypoint':['/bin/true'],
            'HostConfig':{'NetworkMode':'none','AutoRemove':True},
            'Labels':{'nlpu.experiment':'D2-runtime-recovery'}})
        connection.request('POST', '/v1.47/containers/create?name='+identity, body, {'Content-Type':'application/json'})
        response = connection.getresponse(); result = json.loads(response.read())
        if response.status != 201:
            return False, 'DOCKER_CREATE_HTTP_'+str(response.status)
        connection.request('DELETE', '/v1.47/containers/'+result['Id'])
        response = connection.getresponse(); response.read()
        return response.status == 204, 'CREATE_DELETE_ROUNDTRIP'
    except (OSError, http.client.HTTPException, ValueError) as error:
        return False, type(error).__name__+': '+str(error)[:200]
    finally:
        connection.close()


def run(output):
    with (output/'runtime-wait.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = safe_to_resume(output)
        base = plan['targets'][0]['base_sha']
        root = output/'execution-root'; bench = root/'sdd-bench/scrapy-sdd'
        image = read(bench/'batch/images'/base/'deployment-lock.json')['images']['agent']['image_id']
        name = 'nlpu-d2-runtime-recovery-'+sha(output/'plan.json')[:12]
        attempt = 0
        while True:
            safe_to_resume(output); attempt += 1
            ready, reason = runtime_ready(image, name)
            status = {'at':now(), 'group':'D2', 'stage':'WAITING_FOR_DOCKER_CREATE',
                      'probe_attempt':attempt, 'runtime_ready':ready, 'reason':reason,
                      'formal_starts':0, 'automatic_model_retries':0}
            write(output/'runtime-wait.json', status); write(output/'execution-status.json', status)
            print(json.dumps(status), flush=True)
            if ready:
                break
            time.sleep(60)
        safe_to_resume(output)
        command = [sys.executable,'-B','-u','-m','experiment.test_intention.dynamic_d2_experiment',
                   'workflow','--output',str(output)]
        with (output/'workflow-runtime-resume.log').open('xb') as log:
            process = subprocess.Popen(command, cwd=root, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        stat = Path(f'/proc/{process.pid}/stat').read_text().split(') ',1)[1].split()
        write(output/'workflow-process.json', {'pid':process.pid,'start_ticks':stat[19], 'command':command,
            'cwd':str(root),'group':'D2','started_at':now(),'reason':'Runtime create recovered; no formal target previously started'})
        code = process.wait()
        print(json.dumps({'at':now(),'workflow_exit_code':code,'automatic_model_retries':0}),flush=True)
        return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True); args = parser.parse_args()
    return run(args.output.resolve())


if __name__=='__main__':
    sys.exit(main())
