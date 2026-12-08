"""Passive page-2 usage events; stdlib only, never an Agent delivery requirement."""
from collections import Counter
import fcntl
import json
from pathlib import Path
import time
import uuid

VERSION = 'ti-page2-usage-v1'


def initialize(directory, context=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o777)
    metadata = directory/'context.json'
    if not metadata.exists():
        metadata.write_text(json.dumps({'version':VERSION,'context':context or {}},sort_keys=True)+'\n')
    events = directory/'events.jsonl'
    events.touch(exist_ok=True); events.chmod(0o666)
    return directory


def observe(directory, identity, base_sha, output_bytes):
    directory = Path(directory)
    if not directory.exists():
        initialize(directory)
    event = {'version':VERSION,'event':'page2_expansion','event_id':uuid.uuid4().hex,
             'time_ns':time.time_ns(),'identity':identity,'base_sha':base_sha,
             'output_bytes':output_bytes}
    with (directory/'events.jsonl').open('a') as stream:
        fcntl.flock(stream,fcntl.LOCK_EX)
        stream.write(json.dumps(event,sort_keys=True)+'\n'); stream.flush()
    return event


def summary(directory):
    directory = Path(directory)
    path = directory/'events.jsonl'
    if not path.is_file():
        return {'status':'MISSING','page2_expansions':None,'distinct_tests':None,'per_test':{}}
    counts = Counter(); invalid = 0; seen = set(); total_bytes = 0
    with path.open() as stream:
        fcntl.flock(stream,fcntl.LOCK_SH)
        for line in stream:
            try:
                value = json.loads(line)
                if (value['version'] != VERSION or value['event']!='page2_expansion'
                        or not isinstance(value['identity'],str) or not value['identity']
                        or value['event_id'] in seen or type(value['output_bytes']) is not int):
                    raise ValueError('invalid event')
                seen.add(value['event_id']); counts[value['identity']] += 1
                total_bytes += value['output_bytes']
            except (ValueError,TypeError,KeyError):
                invalid += 1
    return {'version':VERSION,'status':'RECORDED' if not invalid else 'PARTIAL',
            'page2_expansions':sum(counts.values()),'distinct_tests':len(counts),
            'repeat_expansions':sum(counts.values())-len(counts),
            'output_bytes':total_bytes,'invalid_events':invalid,'per_test':dict(sorted(counts.items())),
            'meaning':'successful reader page-2 emissions, not proof of attention or comprehension'}
