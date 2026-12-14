"""Publish an opt-in C/D v2 from frozen v1 evidence, without recollection/models."""
import argparse
import json
from pathlib import Path
import shutil

from .stage_b_bundle import checked, write
from .search_view import sha

PUBLIC = Path(__file__).resolve().parents[2]/'sdd-bench/scrapy-sdd/batch/public_detect'
GUIDE = '''

## V2 investigation (same search, source methods and evidence)

shared lists compact neighbor IDs, short summaries, shared-function counts and
the rarest function's complete-test frequency. Order and membership are unchanged.
Full bilateral paths: shared TEST_ID --with OTHER_TEST_ID. Read summaries/source
with detail OTHER_TEST_ID --field summary and source OTHER_TEST_ID. trace lists
actual per-execution edges and key paths before node inventory. --depth 0 and
--instance retain their previous meaning. Continue all views with next_offset;
offsets belong to this version, not v1. Default limits are 8 units/6000 bytes,
maximum 25/12000. There is no permanent cutoff or automatic neighbor selection.

Classify the public task as annotation, naming, construction, behavior, mixed or
unknown. For annotation/naming/construction maintenance, first enumerate the
explicit scope inferred from task/base source, including methods with NO current
annotation or matching syntax. Do not infer the task scope from runtime coverage.

    python3 test-intentions/read.py --audit-directory PLAN scope --kind annotation --path 'tests/test_spider*.py'
    python3 test-intentions/read.py --audit-directory PLAN shared 'TEST_ID'
    python3 test-intentions/read.py --audit-directory PLAN shared 'TEST_ID' --with 'OTHER_TEST_ID'
    python3 test-intentions/read.py --audit-directory PLAN source 'OTHER_TEST_ID'

scope is an inventory, not a prediction: every method within the explicit path
patterns remains listed, even with zero saved points. sensitive/point/maintenance
expand saved points and their uncertainty. Calls may be constructors or other
callables. No task type, shared helper, changed name or file membership proves
that every method must change. Check local method content and assertion/reference
maintenance separately, including behavior-preserving migrations and helper-only edits.

Use the same PLAN directory as decisions.py and contract.py. Every TI read must
use --audit-directory PLAN; it writes bounded output receipts, not reasoning.
The reader prints a small audit_seq receipt on stderr; stdout remains the bounded
JSON page. Use that sequence for page notes. Audit metadata is extra reading cost.
Record notes via python3 /run/sdd-public/investigation.py record --directory PLAN
(or test-intentions/investigation.py outside the benchmark), JSON on stdin:

{"type":"task","kind":"annotation","requirement":"public requirement","scope":["tests/test_spider*.py"],"static_reason":"why this scope; enumeration performed or explicit reason for skipping"}
{"type":"seed","id":"TEST_ID","trigger":"why/when this candidate became relevant","action":"query","reason":"investigate potential omissions"}
{"type":"seed","id":"OTHER_ID","trigger":"source inspection","action":"skip","reason":"specific reason, e.g. unavailable trace or budget; unknown is not irrelevant"}
{"type":"page","query_seq":2,"action":"stop","reason":"specific evidence/budget reason for not continuing next_offset"}
{"type":"neighbor","id":"OTHER_ID","seed":"TEST_ID","state":"checked","reason":"method-specific evidence assessed","refs":["source span; decision record"]}

Each selected/pending investigated method needs a shared query or a reason to skip
in D. Query receipts have sequence/time, offsets, visible IDs, byte size and output
hash; status shows missing notes. When a shared/scope page has next_offset, record
continue or stop with a reason; continue requires its actual next-page receipt.
Every exposed shared neighbor needs checked or deferred with a reason. checked
requires an existing per-method decisions.py record with source_expanded exposure;
deferred is not excluded/irrelevant and cannot be selected without further review.
Do not check or select every hit automatically. Do not recursively expand every
neighbor. In C the task/static audit is identical; no runtime evidence is supplied.

    python3 /run/sdd-public/investigation.py check --directory PLAN --group D --draft PLAN/detection-draft.json

V2 finalization and host sealing check this audit. Reasons/source reads are
self-reported; receipts record reader output, not cognitive use or proof of truth.
The final prediction schema is unchanged. Original v1 experiments are unaffected.
'''


def export(source, destination):
    source, destination = Path(source), Path(destination)
    parent = checked(source)
    group = parent.get('material_group')
    expected = 'dynamic-intention-v1' if group == 'D' else 'matched-intention-v1'
    if group not in ('C', 'D') or parent.get('representation_format') != expected:
        raise ValueError('V2_REQUIRES_FROZEN_C_OR_D_V1')
    if destination.exists():
        raise ValueError('Refusing overwrite')
    # Independent copies: later chmod/edit cannot modify the frozen parent through hard links.
    shutil.copytree(source, destination)
    (destination/'read.py').rename(destination/'v1_read.py')
    code = Path(__file__).parent
    for name in ('investigation_reader.py', 'scope_view.py'):
        shutil.copyfile(code/name, destination/('read.py' if name == 'investigation_reader.py' else name))
    if group == 'D':
        shutil.copyfile(code/'dynamic_view_v2.py', destination/'dynamic_view_v2.py')
    shutil.copyfile(PUBLIC/'investigation.py', destination/'investigation.py')
    (destination/'README.md').write_text((source/'README.md').read_text()+GUIDE)
    additions = ['v1_read.py', 'scope_view.py', 'investigation.py', 'dynamic_view_v2.py']
    (destination/'.rgignore').write_text((source/'.rgignore').read_text()+'\n'+'\n'.join(additions)+'\n')
    preserved = {p: h for p, h in parent['files'].items() if p not in ('read.py', 'README.md', '.rgignore')}
    if any(sha(destination/p) != h for p, h in preserved.items()):
        raise ValueError('FROZEN_EVIDENCE_CHANGED')
    manifest = dict(parent, representation_format=('dynamic-intention-v2' if group == 'D' else 'matched-intention-v2'),
                    investigation_version='investigation-v2', v1_parent_manifest_sha256=sha(source/'manifest.json'),
                    presentation_contract={'shared': 'compact; same ordering, full --with witnesses',
                                           'trace': 'edges/paths before inventory; no old rows removed',
                                           'scope': 'all source methods in explicit path patterns, no selection'})
    manifest['files'] = {p.relative_to(destination).as_posix(): sha(p) for p in sorted(destination.rglob('*'))
                         if p.is_file() and p != destination/'manifest.json'}
    write(destination/'manifest.json', manifest)
    checked(destination)
    return {'base_sha': parent['base_sha'], 'group': group, 'path': str(destination/'manifest.json'),
            'sha256': sha(destination/'manifest.json'), 'parent_sha256': sha(source/'manifest.json'),
            'preserved_files': len(preserved), 'new_model_calls': 0, 'new_test_executions': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(export(args.source, args.output)))


if __name__ == '__main__':
    main()
