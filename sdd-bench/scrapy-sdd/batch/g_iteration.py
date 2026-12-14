"""Host-only G delivery: validate session/workspace, then package committed state."""
import json
from pathlib import Path

from .public_detect import iteration,contract


def finish(directory,material,execution,repository,expected,current_workspace_sha256):
    if current_workspace_sha256 != expected['workspace_sha256']:
        raise ValueError('G_WORKSPACE_CHANGED')
    log=Path(execution)/'agent.jsonl'
    budget=iteration.budget_exhausted(log)
    context,payload,reference=iteration.load(directory,material,expected,recovery=budget)
    if payload is None:
        raise ValueError('G_NO_COMMITTED_SNAPSHOT')
    draft=payload['state']['draft']
    check=contract.validate(draft,repository,'testcase-v1')
    if not check['structure_valid'] or not check['identity_valid']:
        raise ValueError('G_INVALID_SNAPSHOT_CANDIDATES')
    if budget:
        # Recovery does not create a convergence claim or planning artifacts.
        contract.atomic_json(Path(directory)/'detection-draft.json',draft)
        contract.atomic_json(Path(execution)/'detection-draft.json',draft)
        status='ROLLOUT_RECOVERED'
    else:
        delivery_path=iteration.safe_root(directory)/'delivery.json'
        if delivery_path.is_symlink():
            raise ValueError('G_UNSAFE_DELIVERY')
        delivery=json.loads(delivery_path.read_text())
        if (delivery.get('status')!='NORMAL' or delivery.get('snapshot')!=reference['sha256'] or
                delivery.get('context_sha256')!=iteration.digest(context) or not payload['state']['converged'] or
                json.loads((Path(directory)/'detection-draft.json').read_text())!=draft):
            raise ValueError('G_NOT_FINALIZED')
        terminal=None
        for line in log.read_text().splitlines():
            try:event=json.loads(line)
            except ValueError:continue
            if event.get('type') in {'turn.failed','turn.completed'}:terminal=event['type']
        if terminal!='turn.completed':
            raise ValueError('G_AGENT_NOT_COMPLETED')
        status='NORMAL'
    report={'version':iteration.VERSION,'status':status,'round':payload['state']['round'],
            'snapshot':reference['sha256'],'confirmed':len(draft['candidates']),
            'pending':len(payload['state']['pending']),'converged':payload['state']['converged'],
            'skipped_invalid':reference['skipped_invalid'],
            'agent_completed':not budget,'old_delivery_rule':'FAILURE' if budget else 'NORMAL',
            'planning_completion':'NOT_INFERRED' if budget else 'AGENT_REPORTED',
            'context_sha256':iteration.digest(context)}
    contract.atomic_json(Path(execution)/'g-delivery.json',report)
    return report


def prompt(method,planning,phases):
    return (
        f'Perform only the {method} Detect planning phases ({phases}). Read /task-input/task.md '
        'and /workspace/test-intentions/README.md. Do not run tests or modify project code/tests. '
        f'The method planning directory is exactly {planning}; keep required SDD artifacts there. '
        'Use task requirements plus paged TI and on-demand menu/shared/tree information to judge '
        'existing test method-content edits. Use only the task and these TI/shared/tree records '
        'as judgment evidence; do not inspect original test or production source for verification. '
        'All base tests remain independently searchable. Search defaults to 100 compact results '
        'using field-weighted BM25 with the configured G field weights. Read menu TEST_ID, show TEST_ID '
        '(--page 2 when useful), tree TEST_ID, or search --details and match --ref as needed. '
        'Menu entries are test intention, shared, and call tree. The call tree '
        'has this test at depth 0, direct callees at depth 1, and their callees at depth 2; '
        'helpers also occupy a call level. '
        'The test intention menu lists page1/page2 field names with one read template: '
        'match TEST_ID --ref /FIELD_PATH. Use the menu test identity and replace dots '
        'in the chosen field name with slashes (facts.calls -> /facts/calls). '
        'Read individual fields directly as needed, including page2 fields; reading '
        'a whole page first is not required. '
        'Unknown/ambiguous tree targets do not prove runtime execution. Shared functions alone '
        'never prove that methods require edits. Do not fetch the PR/diff or hidden labels. '
        'SDD tools are shell functions loaded by BASH_ENV; fallback is python3 /run/sdd-public/tool.py TOOL ARGS. '
        'Use grep/find/python3 when rg is unavailable; do not install tools or inspect runtime configuration. '
        'Keep the method-level target: exact existing source test names, parameterized methods counted once. '
        'Exclude added/deleted tests, helpers/fixtures, method renames/moves and AST-identical formatting. '
        'An explicit API/reference/mock/assertion/annotation/construction migration can require local '
        'method edits even if behavior is preserved. If a helper-only edit suffices, do not select all its users. '
        'A production-internal refactor preserving interfaces/assertions does not establish local edits. '
        'First select 1-5 seeds: an explicit task requirement OR a corresponding TI fact suffices; '
        'if none qualifies, choose the most likely one. Seeds and final selected methods are separate. '
        f'Use python3 /run/sdd-public/iteration.py commit --directory {planning}, reading change JSON '
        'from stdin as documented in the guide. First commit includes seeds and freezes their COMPLETE '
        'neighbor union once. Later commits omit seeds; no new candidate triggers another expansion. '
        'Read neighbors --directory PLAN (20 per page; follow next_offset) or shared SEED --with NEIGHBOR '
        '--directory PLAN. Investigate chosen candidates from that frozen pool or new full-library searches. '
        'Keep short per-method selected/excluded/pending reasons in the round upserts; no decisions.py '
        'or D2 investigation audit is required. Enqueue remaining active candidates; the complete pool is '
        'not a mandatory per-neighbor audit list. Each commit validates and atomically saves a full snapshot; '
        'the receipt reports round/confirmed/pending/snapshot. Revise or withdraw selections as evidence changes. '
        'Convergence requires pending empty and more_leads=false; unchanged predictions alone do not suffice. '
        'A final empty prediction is allowed. Iterations share the existing one-session token/time budget. '
        'At the single native remaining-10000-token reminder: 检查待调查规模，及时提交已完成轮次. '
        'Do not estimate remaining tokens from bytes/provider usage. Commit completed rounds before continuing. '
        f'When converged, run python3 /run/sdd-public/iteration.py finalize --directory {planning}; '
        'it validates and writes detection-draft.json with the unchanged candidates/path/symbols/reason schema. '
        'Then end promptly after required planning artifacts. Do not separately loop save/check/finalize. '
        'On explicit rollout exhaustion only the host can package the last valid completed snapshot; '
        'that is recovered partial delivery, not normal completion. No completed snapshot means failure. '
    )
