"""Freeze a closed-PR population, sample it, and reuse the existing raw collector.

No screening, method mining, prompt generation, or model calls occur here.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collector.collect import fetch_pull_request_record, _write_records_atomic
from collector.github_client import BASE_URL, GitHubClient
from collector.models import PullRequestRecord
from experiment.mine_samples import RepositoryCache


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def save(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def load(path: Path) -> Any:
    return json.loads(path.read_text())


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sample_size(population: int, z: float = 1.96, margin: float = .05,
                proportion: float = .5) -> int:
    if population < 1 or not 0 < proportion < 1 or not 0 < margin < 1 or z <= 0:
        raise ValueError('Invalid sample-size parameters')
    a = z * z * proportion * (1 - proportion)
    return math.ceil(population * a / (margin * margin * (population - 1) + a))


def choose(population: list[dict], size: int, seed: int, repository: str) -> list[dict]:
    ordered = sorted(population, key=lambda r: int(r['number']))
    if len({r['number'] for r in ordered}) != len(ordered):
        raise ValueError('Duplicate PR in population')
    if any(r['state'] != 'closed' for r in ordered):
        raise ValueError('Population contains a non-closed PR')
    # A repository-specific seed keeps results independent of repository order.
    rng = random.Random(f'{seed}:{repository}')
    return sorted(rng.sample(ordered, size), key=lambda r: r['number'])


def calculator(population: int, path: Path) -> dict:
    url = 'https://www.calculator.net/sample-size-calculator.html?' + urlencode(
        dict(type=1, cl=95, ci=5, pp=50, ps=population, x='Calculate'))
    if not path.exists():
        with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=30) as response:
            path.write_bytes(response.read())
    plain = re.sub(r'<[^>]+>', ' ', path.read_text())
    match = re.search(r'Sample size:\s*([\d,]+)', plain)
    expected = sample_size(population)
    if not match or int(match[1].replace(',', '')) != expected:
        raise RuntimeError('Calculator result missing or disagrees with finite-population formula')
    return dict(population=population, sample_size=expected, url=url,
                response_sha256=digest(path), confidence=.95, z=1.96,
                margin=.05, proportion=.5, rounding='ceiling')


class CollectionClient(GitHubClient):
    """Keep collector parsing unchanged; add proven empty-comment caching."""
    rates: dict[str, dict] = {}
    rate_lock = threading.Lock()
    rate_log: Path | None = None

    def __init__(self, token: str):
        super().__init__(token)
        self.empty: set[str] = set()

    def get_json(self, url, params=None):
        if url in self.empty:
            return [], {}
        resource = 'search' if '/search/' in url else 'core'
        for attempt in range(6):
            self.wait_for_rate(resource)
            try:
                result, headers = super().get_json(url, params)
                break
            except RuntimeError as exc:
                message = str(exc).lower()
                if not any(term in message for term in ('rate limit', 'too many requests')):
                    raise
                with self.rate_lock:
                    rate = self.rates.setdefault(resource, {})
                    deadline = max(time.time() + 60 * (attempt + 1), rate.get('reset', 0) + 3)
                    rate.update(remaining=0, reset=deadline)
                    if self.rate_log:
                        with self.rate_log.open('a') as stream:
                            stream.write(json.dumps(dict(at=now(), resource=resource,
                                event='rate_limit_wait', until=deadline)) + '\n')
        else:
            raise RuntimeError('Rate-limit recovery exhausted; checkpoints retained')
        h = {k.lower(): v for k, v in headers.items()}
        if 'x-ratelimit-remaining' in h:
            with self.rate_lock:
                self.rates[h.get('x-ratelimit-resource', resource)] = dict(
                    remaining=int(h['x-ratelimit-remaining']), reset=int(h['x-ratelimit-reset']))
        if isinstance(result, dict) and {'number', 'head', 'base', 'comments', 'review_comments'} <= result.keys():
            if result['comments'] == 0:
                self.empty.add(url.replace('/pulls/', '/issues/') + '/comments')
            if result['review_comments'] == 0:
                self.empty.add(url + '/comments')
        return result, headers

    @classmethod
    def wait_for_rate(cls, resource):
        while True:
            with cls.rate_lock:
                rate = cls.rates.get(resource, {})
                remaining = rate.get('remaining', 1)
                delay = rate.get('reset', 0) + 3 - time.time() if remaining == 0 else 0
            if delay <= 0:
                return
            time.sleep(min(30, delay))


def census(client: GitHubClient, repository: str, folder: Path) -> list[dict]:
    """Enumerate closed PRs; tolerate no duplicate/missing pages in a census pass.

    GitHub pagination is not an atomic historical snapshot. Count and duplicate
    checks detect common drift; the observation interval is recorded explicitly.
    A sealed population is never silently refreshed on resume.
    """
    seal = folder / 'population-seal.json'
    path = folder / 'population.json'
    if seal.exists():
        if digest(path) != load(seal)['sha256']:
            raise RuntimeError('Sealed population was modified')
        return load(path)
    start = now()
    # Search totals can omit unindexed PRs. Count the repository's connection
    # directly and compare it with the fully enumerated REST list instead.
    owner, name = repository.split('/')
    count_query = '''query($owner:String!,$name:String!){
      repository(owner:$owner,name:$name){
        pullRequests(states:[CLOSED,MERGED]){totalCount}
      }}'''
    def count():
        value = client.post_graphql(count_query, {'owner': owner, 'name': name})
        return value['data']['repository']['pullRequests']['totalCount']
    before = count()
    entries = []
    page_count = max(1, math.ceil(before / 100))
    def fetch_page(page):
        payload, _ = client.get_json(f'{BASE_URL}/repos/{repository}/pulls',
            dict(state='closed', sort='created', direction='asc', per_page=100, page=page))
        if not isinstance(payload, list):
            raise RuntimeError('PR census response is not a list')
        reduced = [dict(number=r['number'], state=r['state'],
            base_sha=r['base']['sha'], head_sha=r['head']['sha'],
            merged_at=r['merged_at'], closed_at=r['closed_at'],
            created_at=r['created_at'], updated_at=r['updated_at']) for r in payload]
        save(folder / 'population-pages' / f'page-{page:04}.json', reduced)
        return reduced
    # Page order and the statistical sample remain unchanged. Concurrent HTTP
    # reads avoid making a large census unnecessarily vulnerable to live drift.
    with ThreadPoolExecutor(max_workers=6) as pool:
        for reduced in pool.map(fetch_page, range(1, page_count + 1)):
            entries.extend(reduced)
    after = count()
    if before != after or len(entries) != before or len({r['number'] for r in entries}) != before:
        raise RuntimeError('Closed-PR population changed during enumeration; no sample sealed')
    choose(entries, min(1, len(entries)), 0, repository)  # Validate state and uniqueness.
    save(path, entries)
    save(seal, dict(repository=repository, count=len(entries), sha256=digest(path),
        observed_from=start, observed_until=now(), pages=page_count,
        atomic_snapshot=False, count_before=before, count_after=after,
        count_source='GraphQL repository.pullRequests CLOSED+MERGED; verified by complete REST enumeration'))
    return entries


def validate_record(record: PullRequestRecord, repository: str, selected: dict) -> None:
    if record.repo != repository or record.pr_id != selected['number']:
        raise ValueError('Collected PR identity disagrees with selection')
    if record.base_sha != selected['base_sha'] or record.head_sha != selected['head_sha']:
        raise ValueError('PR revisions changed after population freeze')
    if bool(record.merged) != bool(selected['merged_at']):
        raise ValueError('PR merge state changed after population freeze')
    if record.mining_status != 'not_mined':
        raise ValueError('Raw checkpoint already contains mined data')


def git(repository: Path, *args: str, env=None, binary=False):
    return subprocess.check_output(['git', '-C', str(repository), *args],
        env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', **(env or {})},
        text=not binary, timeout=600, stderr=subprocess.PIPE)


def verify_tree(repository: Path, sha: str, snapshot: Path) -> dict:
    """Verify every tracked blob, executable bit, symlink, and unexpected file."""
    object_format = git(repository, 'rev-parse', '--show-object-format').strip()
    tree = git(repository, 'ls-tree', '-r', '-z', sha, binary=True)
    expected = set()
    python_files = 0
    for row in tree.split(b'\0'):
        if not row:
            continue
        info, name = row.split(b'\t', 1)
        mode, kind, oid = info.decode().split()
        if kind != 'blob':
            raise ValueError('Base contains a submodule; full recursive snapshot requires explicit support')
        relative = os.fsdecode(name)
        expected.add(relative)
        file = snapshot / relative
        meta = file.lstat()
        if mode == '120000':
            if not stat.S_ISLNK(meta.st_mode):
                raise ValueError(f'Expected symlink: {relative}')
            content = os.fsencode(os.readlink(file))
        else:
            if not stat.S_ISREG(meta.st_mode):
                raise ValueError(f'Expected regular file: {relative}')
            if bool(meta.st_mode & 0o111) != (mode == '100755'):
                raise ValueError(f'Executable bit mismatch: {relative}')
            content = file.read_bytes()
        actual = hashlib.new(object_format, f'blob {len(content)}\0'.encode() + content).hexdigest()
        if actual != oid:
            raise ValueError(f'Base blob differs from Git object: {relative}')
        python_files += relative.endswith('.py')
    actual_paths = {str(p.relative_to(snapshot)) for p in snapshot.rglob('*') if p.is_symlink() or p.is_file()}
    if expected != actual_paths:
        raise ValueError('Snapshot contains missing or unexpected files')
    return dict(base_sha=sha, tree_sha=git(repository, 'rev-parse', sha + '^{tree}').strip(),
        files=len(expected), python_files=python_files, all_blobs_verified=True,
        git_metadata_exposed=False, verified_at=now())


def snapshot_base(cache: RepositoryCache, repository: str, sha: str, output: Path) -> dict:
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
        raise ValueError('Invalid base revision')
    clone = cache.ensure_repository(repository)
    cache.ensure_commit(clone, sha)
    if output.exists():
        return verify_tree(clone, sha, output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.base-build-', dir=output.parent) as temporary:
        staging = Path(temporary) / 'source'
        staging.mkdir()
        # A temporary index avoids changing cache HEAD/index and honors all Git
        # tracked files, including ones excluded by git archive export-ignore.
        index = Path(temporary) / 'index'
        env = {'GIT_INDEX_FILE': str(index)}
        git(clone, 'read-tree', sha, env=env)
        git(clone, 'checkout-index', '--all', '--prefix=' + str(staging) + '/', env=env)
        evidence = verify_tree(clone, sha, staging)
        staging.rename(output)
    return evidence


def execute(root: Path, token: str, workers: int) -> None:
    plan = load(root / 'plan.json')
    frozen = root / 'frozen-source'
    for name, expected in plan['source_sha256'].items():
        if digest(frozen / name) != expected:
            raise RuntimeError('Frozen source changed: ' + name)
    client = CollectionClient(token)
    CollectionClient.rate_log = root / 'rate-events.jsonl'
    client.get_json(f'{BASE_URL}/rate_limit')  # Fail authentication before selecting anything.
    state = dict(stage='COLLECTING_POPULATIONS', started_at=now(), repositories={},
                 screening_started=False, mining_started=False, model_calls=0)
    save(root / 'status.json', state)
    selections = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        population_jobs = {repo: pool.submit(census, client, repo, root / repo.replace('/', '__'))
                           for repo in plan['repositories']}
        populations = {repo: job.result() for repo, job in population_jobs.items()}
    for repository in plan['repositories']:
        folder = root / repository.replace('/', '__')
        population = populations[repository]
        calculation = calculator(len(population), root / f'calculator-population-{len(population)}.html')
        selected = choose(population, calculation['sample_size'], plan['seed'], repository)
        selection_path = folder / 'selection.json'
        selection = dict(repository=repository, seed=plan['seed'], calculation=calculation, records=selected)
        if selection_path.exists() and load(selection_path) != selection:
            raise RuntimeError('Existing selection disagrees with sealed population and plan')
        save(selection_path, selection)
        selections[repository] = selected
        state['repositories'][repository] = dict(population=len(population), target=len(selected), raw=0, bases=0)
        save(root / 'status.json', state)
    files = [root / repo.replace('/', '__') / name for repo in selections
             for name in ('selection.json', 'population.json', 'population-seal.json')]
    save(root / 'selection-seal.json', dict(created_at=now(),
        plan_sha256=digest(root / 'plan.json'),
        files={str(p.relative_to(root)): digest(p) for p in files}))
    state['stage'] = 'COLLECTING_RAW'
    save(root / 'status.json', state)

    def fetch(repository, selected):
        folder = root / repository.replace('/', '__')
        checkpoint = folder / 'record-checkpoints' / f"pr-{selected['number']}.json"
        if checkpoint.exists():
            record = PullRequestRecord.from_dict(load(checkpoint))
        else:
            owner, repo = repository.split('/')
            record = fetch_pull_request_record(CollectionClient(token), owner, repo, selected['number'])
        validate_record(record, repository, selected)
        save(checkpoint, record.to_dict())
        return record

    records = {repo: {} for repo in selections}
    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(fetch, repo, selected): (repo, selected['number'])
                for repo, selected_items in selections.items() for selected in selected_items}
        for job in as_completed(jobs):
            repo, number = jobs[job]
            try:
                record = job.result()
                records[repo][number] = record
                state['repositories'][repo]['raw'] = len(records[repo])
            except Exception as exc:
                failures.append(dict(repository=repo, number=number, error_type=type(exc).__name__, error=str(exc)))
            state['raw_failures'] = len(failures)
            save(root / 'status.json', state)
    save(root / 'raw-failures.json', failures)
    for repo, by_number in records.items():
        output = root / repo.replace('/', '__') / 'raw_prs' / (repo.replace('/', '__') + '.jsonl')
        output.parent.mkdir(parents=True, exist_ok=True)
        _write_records_atomic(output, [by_number[n] for n in sorted(by_number)])
    if failures:
        raise RuntimeError('Raw collection incomplete; resume uses durable checkpoints without replacing failed PRs')
    state['stage'] = 'BUILDING_BASE_SNAPSHOTS'
    save(root / 'status.json', state)
    cache = RepositoryCache(root / 'git-cache')
    snapshot_index = []
    for repo, selected_items in selections.items():
        seen = {}
        for selected in selected_items:
            sha = selected['base_sha']
            output = root / 'base-snapshots' / repo.replace('/', '__') / sha
            if sha not in seen:
                seen[sha] = snapshot_base(cache, repo, sha, output)
                save(output.parent / (sha + '.verification.json'), seen[sha])
                state['repositories'][repo]['bases'] = len(seen)
                save(root / 'status.json', state)
            snapshot_index.append(dict(repository=repo, pr_id=selected['number'], base_sha=sha,
                path=str(output), verification=seen[sha]))
    save(root / 'base-snapshot-index.json', snapshot_index)
    seal_files = [root / 'plan.json', root / 'selection-seal.json', root / 'base-snapshot-index.json']
    seal_files += list(root.glob('*/raw_prs/*.jsonl'))
    seal_files += list(root.glob('*/record-checkpoints/*.json'))
    seal_files += list(root.glob('base-snapshots/*/*.verification.json'))
    save(root / 'collection-seal.json', dict(status='PASS', completed_at=now(),
        raw_records=sum(len(v) for v in records.values()), base_mappings=len(snapshot_index),
        unique_bases=len({(r['repository'], r['base_sha']) for r in snapshot_index}),
        files={str(p.relative_to(root)): digest(p) for p in seal_files}))
    state['stage'] = 'COLLECTED_AWAITING_FILTER_REVIEW'
    state['completed_at'] = now()
    save(root / 'status.json', state)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--token-file', type=Path)
    parser.add_argument('--workers', type=int, default=4, choices=range(1, 7))
    args = parser.parse_args()
    token = args.token_file.read_text().strip() if args.token_file else os.environ.get('GITHUB_TOKEN', '')
    if not token:
        save(args.root / 'status.json', dict(stage='AUTH_REQUIRED', updated_at=now(),
            screening_started=False, mining_started=False, model_calls=0))
        print('AUTH_REQUIRED: use a protected token file or environment variable.')
        return 2
    try:
        execute(args.root, token, args.workers)
        return 0
    except Exception as exc:
        path = args.root / 'status.json'
        state = load(path) if path.exists() else {}
        # Store a classification, never request headers, credential contents, or
        # raw exception bodies in the top-level authentication report.
        message = str(exc)
        stage = 'AUTH_REQUIRED' if '401' in message else 'INCOMPLETE'
        state.update(stage=stage, error_type=type(exc).__name__, updated_at=now(),
                     screening_started=False, mining_started=False, model_calls=0)
        save(path, state)
        print('INCOMPLETE: ' + type(exc).__name__ + '; checkpoints retained.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
