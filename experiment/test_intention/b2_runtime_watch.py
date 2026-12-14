"""Observe B2's own pending Docker commands; no retries or runtime mutations."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time


def read(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def sample(output):
    process = read(output / 'workflow-process.json', {})
    try:
        stat = (Path('/proc') / str(process['pid']) / 'stat').read_text().split(') ', 1)[1].split()
        alive = stat[0] != 'Z' and stat[19] == str(process['start_ticks'])
    except (OSError, KeyError, IndexError):
        alive = False
    pending = []
    uptime = float(Path('/proc/uptime').read_text().split()[0])
    if alive:
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / 'stat').read_text().split(') ', 1)[1].split()
                if fields[1] != str(process['pid']):
                    continue
                args = (entry / 'cmdline').read_bytes().decode().split('\0')
                if not args or Path(args[0]).name != 'docker':
                    continue
                age = uptime - int(fields[19]) / os.sysconf('SC_CLK_TCK')
                action = 'create' if len(args) > 1 and args[1] == 'create' else 'compose' if 'compose' in args else 'other'
                if age >= 120 and action != 'other':
                    pending.append({'pid': int(entry.name), 'age_seconds': round(age), 'action': action})
            except (OSError, ValueError, IndexError):
                continue
    stage = read(output / 'execution-status.json', {}).get('stage')
    active = bool(pending) and stage in ('PREPARING_NO_MODELS', 'CONTAINER_PROBES_NO_MODELS')
    return {'at': datetime.now(timezone.utc).isoformat(), 'group': 'B2', 'active': active,
            'workflow_alive': alive, 'pending_own_docker_commands': pending,
            'plan_sha256': hashlib.sha256((output / 'plan.json').read_bytes()).hexdigest(),
            'automatic_model_retries': 0, 'runtime_mutations': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    output = parser.parse_args().output.resolve()
    with (output / 'runtime-watch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            value = sample(output)
            path = output / 'runtime-wait.json'
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(value, indent=2) + '\n')
            temporary.replace(path)
            print(json.dumps(value), flush=True)
            if not value['workflow_alive'] or (output / 'completion.json').exists():
                break
            time.sleep(30)


if __name__ == '__main__':
    main()
