"""Independently reload and verify a completed closed-PR collection delivery."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import hashlib
import os
from pathlib import Path
import stat

from collector.closed_sample import (choose, digest, git, load, now, sample_size, save)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def check_hashes(root: Path, files: dict) -> None:
    for relative, expected in files.items():
        path = (root / relative).resolve()
        require(path.is_relative_to(root.resolve()), 'Seal references a path outside the collection')
        require(digest(path) == expected, 'Sealed file changed: ' + relative)


def verify_tree_native(repository: Path, sha: str, snapshot: Path) -> dict:
    """Use Git's native raw hashing independently of the snapshot constructor.

    --no-filters is essential: normalizing a modified CRLF file or running a
    clean filter would hide a byte mismatch. Symlinks hash their target text;
    newline-bearing paths use a raw Python fallback instead of line transport.
    """
    require(not (snapshot / '.git').exists(), 'Snapshot exposes Git metadata')
    actual = {}
    pending = [(str(snapshot), '')]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                relative = prefix + entry.name
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    pending.append((entry.path, relative + '/'))
                else:
                    actual[relative] = mode
    expected = {}
    regular = []
    fallback = []
    tree = git(repository, 'ls-tree', '-r', '-z', sha, binary=True)
    for row in tree.split(b'\0'):
        if not row:
            continue
        info, raw_name = row.split(b'\t', 1)
        mode, kind, oid = info.decode().split()
        require(kind == 'blob', 'Base contains an unsupported submodule')
        name = os.fsdecode(raw_name)
        require(name in actual, 'Missing base file: ' + name)
        expected[name] = oid
        path = snapshot / name
        if mode == '120000':
            require(stat.S_ISLNK(actual[name]), 'Expected symlink: ' + name)
            fallback.append((name, os.fsencode(os.readlink(path))))
        else:
            require(stat.S_ISREG(actual[name]), 'Expected regular file: ' + name)
            require(bool(actual[name] & 0o111) == (mode == '100755'), 'Executable bit mismatch: ' + name)
            if '\n' in name or '\r' in name:
                fallback.append((name, path.read_bytes()))
            else:
                regular.append(name)
    require(set(actual) == set(expected), 'Snapshot contains unexpected files')
    if regular:
        import subprocess
        payload = b''.join(os.fsencode(str(snapshot / name)) + b'\n' for name in regular)
        result = subprocess.run(['git', '-C', str(repository), 'hash-object', '--no-filters', '--stdin-paths'],
            input=payload, capture_output=True, timeout=600, check=True)
        oids = result.stdout.decode().splitlines()
        require(len(oids) == len(regular), 'Native Git returned an unexpected hash count')
        for name, oid in zip(regular, oids):
            require(oid == expected[name], 'Base blob differs from Git object: ' + name)
    if fallback:
        object_format = git(repository, 'rev-parse', '--show-object-format').strip()
        for name, content in fallback:
            oid = hashlib.new(object_format, f'blob {len(content)}\0'.encode() + content).hexdigest()
            require(oid == expected[name], 'Base symlink or special-path blob mismatch: ' + name)
    return dict(base_sha=sha, tree_sha=git(repository, 'rev-parse', sha + '^{tree}').strip(),
        files=len(expected), python_files=sum(name.endswith('.py') for name in expected),
        all_blobs_verified=True, git_metadata_exposed=False, verified_at=now(),
        verification_engine='git hash-object --no-filters and independent filesystem enumeration')


def verify(root: Path) -> dict:
    root = root.resolve()
    save(root / 'verification-progress.json', dict(stage='VERIFYING_SEALS', started_at=now()))
    plan = load(root / 'plan.json')
    collection_seal = load(root / 'collection-seal.json')
    require(collection_seal['status'] == 'PASS', 'Collector did not seal a complete delivery')
    check_hashes(root, collection_seal['files'])
    selection_seal = load(root / 'selection-seal.json')
    require(selection_seal['plan_sha256'] == digest(root / 'plan.json'), 'Plan changed after selection')
    check_hashes(root, selection_seal['files'])
    initial_path = root / 'selection-seal-first.json'
    if initial_path.exists():
        initial = load(initial_path)
        require(initial['files'] == selection_seal['files'] and
                initial['plan_sha256'] == selection_seal['plan_sha256'],
                'Sample or plan differs from the first sealed selection')
    check_hashes(root / 'frozen-source', plan['source_sha256'])
    snapshots = load(root / 'base-snapshot-index.json')
    mappings = {(r['repository'], r['pr_id']): r for r in snapshots}
    require(len(mappings) == len(snapshots), 'Duplicate PR to base mapping')
    sources = {}
    for repository in plan['repositories']:
        selection = load(root / repository.replace('/', '__') / 'selection.json')
        for selected in selection['records']:
            sources[(repository, selected['number'])] = selected
    require(set(mappings) == set(sources), 'Snapshot identities differ from sealed selection')
    targets = {}
    for key, mapping in mappings.items():
        repository, _ = key
        sha = sources[key]['base_sha']
        expected_path = root / 'base-snapshots' / repository.replace('/', '__') / sha
        require(mapping['base_sha'] == sha and Path(mapping['path']) == expected_path,
                'Base mapping path or revision mismatch')
        targets[(repository, sha)] = expected_path
    preverified = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(verify_tree_native, root / 'git-cache' / repository.replace('/', '__'), sha, path):
                (repository, sha) for (repository, sha), path in targets.items()}
        for future in as_completed(jobs):
            preverified[jobs[future]] = future.result()
            if len(preverified) % 25 == 0:
                save(root / 'verification-progress.json', dict(stage='VERIFYING_BASE_CONTENT',
                    unique_bases_verified=len(preverified), target=len(targets), workers=4,
                    verified_blob_instances=sum(r['files'] for r in preverified.values()), updated_at=now()))
    save(root / 'verification-progress.json', dict(stage='VERIFYING_RAW_AND_MAPPINGS',
        unique_bases_verified=len(preverified), target=len(targets), updated_at=now()))
    expected_mappings = set()
    bases = {}
    page_digests = {}
    summaries = []
    for repository in plan['repositories']:
        folder = root / repository.replace('/', '__')
        population = load(folder / 'population.json')
        population_seal = load(folder / 'population-seal.json')
        selection = load(folder / 'selection.json')
        require(population_seal['sha256'] == digest(folder / 'population.json'), 'Population changed')
        require(population_seal['count'] == len(population), 'Population count mismatch')
        require(population_seal['count_before'] == population_seal['count_after'] == len(population),
                'Population observation count drift')
        replayed_population = []
        for page in range(1, population_seal['pages'] + 1):
            page_path = folder / 'population-pages' / f'page-{page:04}.json'
            replayed_population.extend(load(page_path))
            page_digests[str(page_path.relative_to(root))] = digest(page_path)
        require(replayed_population == population, 'Population differs from saved API pages')
        wanted = sample_size(len(population))
        require(len(selection['records']) == wanted, 'Wrong calculator sample size')
        require(selection['calculation']['sample_size'] == wanted, 'Calculation record differs from sample')
        calculation_file = root / f'calculator-population-{len(population)}.html'
        require(digest(calculation_file) == selection['calculation']['response_sha256'], 'Calculator response changed')
        replayed = choose(population, wanted, plan['seed'], repository)
        require(replayed == selection['records'], 'Sample replay differs from selection')
        selected = {r['number']: r for r in selection['records']}
        raw_path = folder / 'raw_prs' / (repository.replace('/', '__') + '.jsonl')
        import json
        records = [json.loads(line) for line in raw_path.read_text().splitlines() if line.strip()]
        require(len(records) == wanted, 'Raw count differs from requested count')
        require({r['pr_id'] for r in records} == set(selected), 'Raw PR identities differ from selection')
        manifest_path = raw_path.parent / 'manifest.json'
        if manifest_path.exists():
            manifest = load(manifest_path)
            entry = manifest['repos'][repository.replace('/', '__')]
            require(manifest['schema_version'] == 3 and entry['file'] == raw_path.name and
                    entry['pr_count'] == len(records) and entry['pr_ids'] == [r['pr_id'] for r in records],
                    'Raw manifest differs from data')
            require(manifest['closed_sample']['raw_sha256'] == digest(raw_path), 'Raw manifest hash differs')
        checkpoint_names = {p.name for p in (folder / 'record-checkpoints').glob('pr-*.json')}
        require(checkpoint_names == {f'pr-{n}.json' for n in selected}, 'Checkpoint identities differ')
        for record in records:
            number = record['pr_id']
            source = selected[number]
            require(record['repo'] == repository, 'Raw repository mismatch')
            require(record['base_sha'] == source['base_sha'] and record['head_sha'] == source['head_sha'],
                    'Raw base/head mismatch')
            require(bool(record['merged']) == bool(source['merged_at']), 'Raw merge state mismatch')
            require(record['mining_status'] == 'not_mined' and not record['test_changes']
                    and not record['method_test_pairs'], 'Collection advanced into mining')
            require(record == load(folder / 'record-checkpoints' / f'pr-{number}.json'),
                    'Checkpoint differs from aggregate raw')
            key = (repository, number)
            expected_mappings.add(key)
            mapping = mappings[key]
            sha = record['base_sha']
            require(mapping['base_sha'] == sha, 'Base mapping revision mismatch')
            expected_path = root / 'base-snapshots' / repository.replace('/', '__') / sha
            require(Path(mapping['path']) == expected_path, 'Base mapping path mismatch')
            require(not (expected_path / '.git').exists(), 'Snapshot exposes Git metadata')
            base_key = (repository, sha)
            if base_key not in bases:
                bases[base_key] = preverified[base_key]
                saved = load(expected_path.parent / (sha + '.verification.json'))
                for field in ('base_sha', 'tree_sha', 'files', 'python_files', 'all_blobs_verified'):
                    require(saved[field] == bases[base_key][field], 'Base evidence disagrees with independent read')
            for field in ('base_sha', 'tree_sha', 'files', 'python_files', 'all_blobs_verified'):
                require(mapping['verification'][field] == bases[base_key][field], 'Mapping evidence differs from base')
        summaries.append(dict(repository=repository, population=len(population), sample=wanted,
            raw=len(records), merged=sum(bool(r['merged']) for r in records),
            unmerged=sum(not r['merged'] for r in records),
            unique_bases=len({r['base_sha'] for r in records}),
            ci_status=dict(Counter(r['ci_status'] for r in records)),
            ci_source=dict(Counter(r['ci_source'] for r in records))))
    require(set(mappings) == expected_mappings, 'Snapshot mappings contain unexpected PRs')
    require(collection_seal['raw_records'] == sum(r['raw'] for r in summaries), 'Collection seal raw count mismatch')
    require(collection_seal['base_mappings'] == len(mappings), 'Collection seal base mappings mismatch')
    require(collection_seal['unique_bases'] == len(bases), 'Collection seal unique base count mismatch')
    report = dict(status='PASS', verified_at=now(), repositories=summaries,
        raw_records=sum(r['raw'] for r in summaries), base_mappings=len(mappings),
        unique_bases=len(bases), verified_blob_instances=sum(r['files'] for r in bases.values()),
        screening_started=False, mining_started=False, model_calls=0,
        scope='Population and sample replay, seals, complete raw/checkpoints, PR/base mappings, every base Git blob')
    save(root / 'collection-verification.json', report)
    save(root / 'verification-progress.json', dict(stage='PASS',
        unique_bases_verified=len(bases), target=collection_seal['unique_bases'], updated_at=now()))
    save(root / 'population-pages-sha256.json', page_digests)
    with (root / 'collection-summary.csv').open('w', newline='') as stream:
        fields = ['repository', 'population', 'sample', 'raw', 'merged', 'unmerged', 'unique_bases']
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(summaries)
    return report


def main() -> int:
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args()
    try:
        report = verify(args.root)
    except Exception as exc:
        save(args.root / 'collection-verification.json',
             dict(status='FAIL', error_type=type(exc).__name__, error=str(exc), verified_at=now()))
        save(args.root / 'verification-progress.json', dict(stage='FAIL',
            error_type=type(exc).__name__, updated_at=now()))
        raise
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
