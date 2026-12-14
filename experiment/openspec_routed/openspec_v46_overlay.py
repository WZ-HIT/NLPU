"""OpenSpec-Routed v4.6 (Rev-2) Detect Overlay — Controlled A/B Ablation (`v4.6-A` vs `v4.6-B`).

Implements the frozen two-arm ablation design on top of the 3-node `detect-driven` schema
(`proposal -> specs -> tasks`; zero `design` artifact):

Common Base (identical in `v4.6-A` and `v4.6-B`):
1. Explicit read-only snapshot no-Git / no-`rg` search rules (`grep -RInE`, `find`, `python3`, `read.py`).
2. Synchronized removal of the fixed `Q3b` `preserved default-argument frame` template slot across all
   6 prompt/schema/skill/config entrypoints (retaining strict candidate-level `Q3b` filtering ONLY when
   `target_resolution == RESOLVED`, optional args are `OMITTED_DEFAULT`, and behavior/warnings stay unchanged).
3. Per-clause `Mode-A` / `Mode-B` independence + 4-point internal signature / direct call / mock target /
   unconsolidated error-branch maintenance check even when external public behavior is preserved.
4. Single-write batch candidate persistence (`decisions.py save-batch`) for all `selected` candidates plus
   genuinely source-expanded competitive exclusions (zero logging of unexpanded weak lexical hits; zero
   per-file/per-task candidate cap; pre-publish `selected` decision check in `fv.py resolve-draft`).

Experimental Contrast (`v4.6-A` Control vs `v4.6-B` Clause-Driven Open Group):
- `v4.6-A` (`ablation="A"`): Retains early `compile-spec-card --card-mode v46a` with flat Top-10
  `must_audit_candidates` and legacy top-5 empty-draft check in `resolve-draft`.
- `v4.6-B` (`ablation="B"`):
  * Dual-path independent search (production symbols/entrypoints + test intentions/callsites) BEFORE
    `compile-spec-card --card-mode v46b` (with `--observed-ids`, `--triggers`, `--expected-terms`, and
    `fv.py show-card` cursor/weak pagination; zero `must_audit_candidates`).
  * 4D `Target-Trigger-Expected` alignment with 2-type gap semantics:
    - `DISCOVERY_GAP` (no candidate executes Target + Trigger) -> 1 targeted follow-up search;
    - `EXPANSION_GAP` (existing test executes Target/Trigger but `expected_alignment=NOT_ASSERTED` or
      `PARTIALLY_ASSERTED` or `trigger_alignment=PARTIAL`) -> expand full method source and evaluate as
      primary positive evidence for `Mode-B` in-place expansion (never mistake `Target` call presence for
      "already covered"!).
  * Tightened 3-condition (`AND`) homologous peer-module scope check (`coverage expansion intent AND
    multi-module/subsystem scope AND not restricted to a single method/branch`) prioritized by structural
    Tier-1 (`shared_base_and_hook_override`) and Tier-2 (`shared_public_interface`) peers.
  * Per-clause review state machine (`SELECTED | NO_METHOD_EDIT | UNRESOLVED_AFTER_REVIEW | NOT_REVIEWED`)
    verified by `fv.py resolve-draft` across BOTH empty and non-empty drafts.
"""
from __future__ import annotations

import yaml

from .openspec_v44_overlay import DETECT_DRIVEN_SCHEMA_NAME


def normalize_v46_ablation(ablation: str) -> str:
    val = (ablation or "").strip().upper()
    if val not in {"A", "B"}:
        raise ValueError(f"Unsupported v4.6 ablation arm: {ablation!r} (expected 'A' or 'B')")
    return val


V46A_PROPOSAL_TEMPLATE = """\
## Why & What Changes
<!-- 1-2 sentences on the task problem/motivation, followed by specific bullet points of production, config, or test changes -->

## Routing & Bounded Scope
- **Stage-1 Completeness Route**: `1A_FULL_PROSE | 1B_SHORT_ANCHORED | 1C_INFO_MISSING`
- **Stage-2 Evolution Route**: `2-P1 | 2-P2 | 2-T1 | 2-T2`
- **Bounded Target Anchors**: <!-- concrete modified production/config/test files & symbols -->

## Explicit PR Facts vs. Compiled Repo Implicit Constraints (`Q2a-Q2d`)
- **Explicit PR Facts**: <!-- verified requirements from /task-input/task.md; separate Verified Facts vs. Ambiguities if 1C -->
- **Compiled Repo Implicit Constraints**: <!-- findings from compile-spec-card: exact_phrase_hits, cross_file_base_suites, interception_hazards, repo_gates, marker_and_version_guards, sibling_matrix roles -->

## Capabilities
- `<capability-path>`: <!-- concise summary of changed/expanded contract covered in specs/<capability-path>/spec.md (or note skip_specs: true if purely mechanical with zero behavior/signature/gate/coverage delta) -->
"""

V46B_PROPOSAL_TEMPLATE = """\
## Why & What Changes
<!-- 1-2 sentences on the task problem/motivation, followed by specific bullet points of production, config, or test changes -->

## Routing, Requirement Clauses (`Target / Trigger / Expected`) & Scope
- **Stage-1 Completeness Route**: `1A_FULL_PROSE | 1B_SHORT_ANCHORED | 1C_INFO_MISSING`
- **Stage-2 Evolution Route**: `2-P1 | 2-P2 | 2-T1 | 2-T2`
- **Requirement Clauses**:
  - `C1`: `Target=<module::Class.method>` | `Trigger=<input/callsite/config condition>` | `Expected=<changed outcome/warning/exception>`
- **Homologous Peer-Module Scope Check (ONLY if coverage-expansion intent AND multi-module/subsystem scope AND not restricted to a single method/branch)**:
  <!-- If triggered, list Tier-1 (shared base + overridden hook) & Tier-2 (shared interface) peer modules: Existing Tested Path | Potential Gap | Keep In Review? (never let the first discovered gap exclude structural peers prematurely; check shared-helper boundary) -->

## Explicit PR Facts vs. Clause Evidence & Repo Implicit Constraints (`Q2a-Q2d`)
- **Explicit PR Facts**: <!-- verified requirements from /task-input/task.md; separate Verified Facts vs. Ambiguities if 1C -->
- **Clause Gaps & Repo Implicit Constraints**: <!-- per-clause DISCOVERY_GAP vs EXPANSION_GAP, cross_file_base_suites, interception_hazards, repo_gates -->

## Capabilities
- `<capability-path>`: <!-- concise summary of changed/expanded contract covered in specs/<capability-path>/spec.md (or note skip_specs: true if purely mechanical with zero behavior/signature/gate/coverage delta) -->
"""

# Common Base across v4.6-A & v4.6-B: fixed Q3b preserved-default scenario slot is REMOVED!
V46_SPEC_TEMPLATE = """\
## ADDED / MODIFIED Requirements

### Requirement: <!-- concrete contract name citing exact internal module::Class.method, parameter, or setting -->
<!-- Normative behavior/interface/typing/deprecation/internal-signature contract using SHALL/MUST and citing concrete internal symbols -->

#### Scenario: <!-- primary changed behavior, new option/trigger combination, or warning emission -->
- **WHEN** <!-- exact input, call signature, pre-instantiated object/config trigger, or @parametrize case -->
- **THEN** <!-- required return value, merged state/side effect, forwarded internal call, or newly emitted Warning class -->

#### Scenario: <!-- paired negative/exception/regex, marker reversal, or edge branch (Q3d) -->
- **WHEN** <!-- invalid/legacy boundary input or obsolete @xfail/@skip/version guard condition -->
- **THEN** <!-- exact raised Exception & match regex, warning-as-error gate, or re-enabled assertion outcome -->
"""

V46A_TASKS_TEMPLATE = """\
## Existing Test Candidate Audit Ledger

- [x] `path/to/test_file.py::TestClass.test_method` -> `DIRECT_SYMBOL_OWNER` -> `SELECT Mode-A | SELECT Mode-B | EXCLUDE` -> <!-- path:line, per-callsite binding, internal signature/mock check, Base* MRO, or gate evidence -->
"""

V46B_TASKS_TEMPLATE = """\
## Clause-Indexed Existing Test Candidate Audit Ledger

### Clause Review Status (`SELECTED | NO_METHOD_EDIT | UNRESOLVED_AFTER_REVIEW`)
- `C1` (`<Target>`): `SELECTED | NO_METHOD_EDIT | UNRESOLVED_AFTER_REVIEW` — <!-- 1-line evidence summary -->

### Source-Expanded Candidate Decisions
- [x] `[C1]` `path/to/test_file.py::TestClass.test_method` -> `Target=RESOLVED, Trigger=PARTIAL|FULL, Expected=NOT_ASSERTED` -> `SELECT Mode-A | SELECT Mode-B | EXCLUDE` -> <!-- path:line, callsite binding, internal signature/mock check, Base* MRO, or gate evidence -->
"""


def _v46_proposal_instruction(ablation: str) -> str:
    arm = normalize_v46_ablation(ablation)
    if arm == "A":
        return (
            "Create `proposal.md` establishing WHY & WHAT changes, locking the Two-Stage Route (`1A|1B|1C` x `2-P1|2-P2|2-T1|2-T2`), "
            "and aligning explicit `/task-input/task.md` facts with `Q2a-Q2d` repository implicit constraints from `fv.py compile-spec-card` "
            "(run `compile-spec-card` BEFORE writing `proposal.md`!).\n"
            "- List every capability whose public or internal behavior, signature, parameter forwarding, mock target, warning, typing, or coverage is affected under `## Capabilities`.\n"
            "- Set `skip_specs: true` in `.openspec.yaml` ONLY when the task is purely mechanical maintenance with zero behavior, signature, gate, or coverage delta."
        )
    return (
        "Create `proposal.md` AFTER completing dual-path independent search (production symbols + existing test callsites) and running `fv.py compile-spec-card --card-mode v46b`.\n"
        "- Explicitly decompose the task into requirement clauses `C1..CK` with `(Target, Trigger, Expected)` and record each clause's `DISCOVERY_GAP` vs `EXPANSION_GAP`.\n"
        "- **Anti-Premature-Narrowing Peer-Module Rule**: ONLY when (1) the task has explicit test-coverage expansion intent, AND (2) scope targets a multi-module family/interface/subsystem, AND (3) the task does NOT restrict work to a single method/branch, include a compact peer-module review table for `tier1_shared_base_and_hook_override` & `tier2_shared_public_interface` peers — ONE discovered coverage gap NEVER defines the entire task scope! (Do not expand `tier3` directory-only siblings; still verify shared-helper boundaries.)\n"
        "- Set `skip_specs: true` in `.openspec.yaml` ONLY when the task is purely mechanical maintenance with zero behavior, signature, gate, or coverage delta."
    )


V46_SPECS_INSTRUCTION = """\
Create `specs/<capability-path>/spec.md` defining `### Requirement:` blocks (using SHALL/MUST) and `#### Scenario:` blocks (`- **WHEN** ... - **THEN** ...`) for every capability in `proposal.md`.
- **DO Cite Concrete Internal Symbols & Triggers**: Name exact internal modules, classes, methods, parameters, pre-instantiated object/config trigger combinations, mock targets, exceptions, `raises(..., match=...)` regexes, and `Warning` classes.
- **Unpack Changed & Paired Negative Branches (`Q3d`) — No Boilerplate Preserved-Default Scenario**: Write `#### Scenario:` blocks for (1) each changed behavior, new parameter/trigger combination, internal signature/forwarding contract, or newly emitted `Warning`, and (2) paired negative/exception/marker-reversal branches (`Q3d`). Write a default-value scenario ONLY when the task explicitly changes a default value (apply `Q3b` at candidate-selection time, not as boilerplate spec prose).
"""


def _v46_tasks_instruction(ablation: str) -> str:
    arm = normalize_v46_ablation(ablation)
    common = (
        "Create `tasks.md` strictly as the **Existing Test Candidate Audit Ledger** over existing `/workspace` tests — NEVER write implementation build tasks and NEVER write \"add a new standalone test in implementation\" to justify `candidates: []`!\n"
        "- Evaluate `Mode-A` and `Mode-B` **independently per requirement clause** (a `Mode-A` conflict on one clause NEVER closes `Mode-B` in-place expansion on another clause!). Even when external public behavior is preserved, check internal signatures, direct internal calls, mock targets, exception regexes, parameter forwarding, and unconsolidated error branches.\n"
        "- Persist all `selected` methods plus genuinely source-expanded competitive exclusions in ONE batch via `decisions.py save-batch` (never log unexpanded weak lexical hits; no per-file/per-task candidate cap)."
    )
    if arm == "A":
        return (
            common
            + "\n- Audit close candidates from `/workspace`, `must_audit_candidates`, and `sibling_matrix` (`- [x] path::symbol -> caller_role -> SELECT Mode-A | SELECT Mode-B | EXCLUDE -> path:line evidence`), applying strict per-callsite `Q3b` (exclude ONLY `RESOLVED` callers whose optional args are `OMITTED_DEFAULT` with unchanged behavior/warnings; never auto-exclude `AMBIGUOUS`/`UNRESOLVED` receivers)."
        )
    return (
        common
        + "\n- Record terminal review status (`SELECTED | NO_METHOD_EDIT | UNRESOLVED_AFTER_REVIEW`) for EVERY clause `C1..CK`. If any clause has `DISCOVERY_GAP`, run ONE targeted search for its Trigger callsite first; if `EXPANSION_GAP` (`Target=RESOLVED`, `Expected=NOT_ASSERTED` or `Trigger=PARTIAL`), expand full method source and judge `Mode-B` in-place expansion! Apply strict per-callsite `Q3b` (never auto-exclude `AMBIGUOUS`/`UNRESOLVED` receivers)."
    )


def render_v46_detect_driven_schema_files(*, ablation: str = "B") -> dict[str, str]:
    """Return relative paths under `/workspace/openspec/schemas/detect-driven/` -> file text for v4.6-A or v4.6-B."""
    arm = normalize_v46_ablation(ablation)
    schema_doc = {
        "name": DETECT_DRIVEN_SCHEMA_NAME,
        "version": 1,
        "description": f"Detect-dedicated 3-artifact workflow v4.6-{arm} (proposal -> specs [WHEN/THEN] -> tasks; zero design node)",
        "artifacts": [
            {
                "id": "proposal",
                "generates": "proposal.md",
                "description": (
                    "Motivation, two-stage routing, bounded scope, capabilities, and explicit PR facts vs. Q2a-Q2d repo implicit constraints"
                    if arm == "A"
                    else "Motivation, two-stage routing, per-clause Target/Trigger/Expected decomposition, conditional peer-module scope table, and clause gaps"
                ),
                "template": "proposal.md",
                "instruction": _v46_proposal_instruction(arm),
                "requires": [],
            },
            {
                "id": "specs",
                "generates": "specs/**/*.md",
                "description": "Concrete symbol-level Requirements and WHEN/THEN Scenarios covering changed triggers, internal/public contracts, and paired error/warning (Q3d) branches",
                "template": "spec.md",
                "instruction": V46_SPECS_INSTRUCTION,
                "requires": ["proposal"],
            },
            {
                "id": "tasks",
                "generates": "tasks.md",
                "description": (
                    "Existing Test Candidate Audit Ledger applying per-clause Mode-A/Mode-B, internal maintenance checks, and per-callsite Q3b-Q3d precision"
                    if arm == "A"
                    else "Clause-indexed Existing Test Candidate Audit Ledger verifying terminal review status for every clause C1..CK and Mode-A/Mode-B/Q3b decisions"
                ),
                "template": "tasks.md",
                "instruction": _v46_tasks_instruction(arm),
                "requires": ["specs"],
            },
        ],
        "apply": {
            "requires": ["tasks"],
            "tracks": "tasks.md",
        },
    }
    schema_yaml = yaml.safe_dump(schema_doc, sort_keys=False, allow_unicode=False, width=100)
    return {
        "schema.yaml": schema_yaml,
        "templates/proposal.md": V46A_PROPOSAL_TEMPLATE if arm == "A" else V46B_PROPOSAL_TEMPLATE,
        "templates/spec.md": V46_SPEC_TEMPLATE,
        "templates/tasks.md": V46A_TASKS_TEMPLATE if arm == "A" else V46B_TASKS_TEMPLATE,
    }


def render_openspec_v46_propose_skill_md(
    *,
    ablation: str = "B",
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    """Render Detect-dedicated `.agents/skills/openspec-propose/SKILL.md` for `v4.6-A` or `v4.6-B`."""
    arm = normalize_v46_ablation(ablation)
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    lines = [
        "---",
        "name: openspec-propose",
        f"description: Non-interactive Detect-stage OpenSpec v4.6-{arm} workflow (`detect-driven`: proposal -> specs -> tasks, no design artifact) for localizing existing repository test functions/methods.",
        "allowed-tools: Bash(openspec:*)",
        "license: MIT",
        "compatibility: Requires openspec CLI.",
        "metadata:",
        "  author: openspec",
        f'  version: "1.0-detect-v4.6{arm.lower()}"',
        '  generatedBy: "1.12.0"',
        "---",
        "",
        f"Propose and audit an existing-test localization change in a **non-interactive, read-only Detect sandbox (`v4.6-{arm}`)** using the 3-artifact **`detect-driven` schema (`proposal -> specs -> tasks`; there is NO `design` artifact)**.",
        "",
        "## Hard Sandbox, No-Git-Index & Zero-Ceremony Rules",
        "- **Read-only & non-interactive**: Do NOT edit project code/tests, do NOT run test runners (`pytest`/`unittest`/`tox`), and NEVER ask clarifying questions.",
        "- **No Git Index or `rg` in `/workspace`**: `/workspace` is a `.git`-stripped read-only snapshot. **Do NOT run `git grep`, `git log`, `git status`, `git diff`, or `rg`** (Git search is disabled and has no index). Use **`grep -RInE`**, **`find`**, **`python3`**, and **`/workspace/test-intentions/read.py`**.",
        "- **Zero redundant OpenSpec CLI ceremony**: Local OpenSpec root is `/workspace/openspec` (writable planning directory `/workspace/openspec/changes`). **NEVER run** `openspec context`, `openspec store`, `openspec list`, `openspec schemas`, `openspec instructions design`, `openspec validate`, or repeated `openspec status` loops, and do NOT `cat`/`sed` back artifacts you just wrote.",
        "",
        f"## Unified Detect Execution Spine (`v4.6-{arm}`)",
        "",
    ]

    if arm == "A":
        lines.extend([
            "1. **Read Task & Lock Base Anchors**",
            "   - Read `/task-input/task.md` completely (PR text, `Referenced Pre-PR Issues`, and `Requirement Readiness Assessment` route: `1A_FULL_PROSE` | `1B_SHORT_ANCHORED` | `1C_INFO_MISSING`).",
            "   - Inspect 1-4 core production/config/test files via `grep -RInE`/`sed` and `/workspace/test-intentions/read.py` (`search --query <TERM> --bounded`, `show '<ID>' --bounded`, `source '<ID>' --repository /workspace --bounded`). For `2-T1` test/docstring/coverage tasks, search `tests/` directly. Never read `/run/fv-tools/fv.py` source.",
        ])
        if spec_compiler:
            lines.extend([
                "",
                "2. **Compile Objective Implicit-Constraint Spec Card (Before Drafting Proposal)**",
                "   - Run ONE early call:",
                f'     `python3 /run/fv-tools/fv.py compile-spec-card --card-mode v46a --repository /workspace --prod-symbols "<path::Class.method,...>" --planned-calls "<new syscalls/warnings>" --anchors "<symbols/versions>" --literal-phrases "<exact phrases separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`',
                "   - Inspect `exact_phrase_hits`, `cross_file_base_suites` (`BaseFile::BaseClass.test_*`), `interception_hazards`, `marker_and_version_guards`, `indirect_couplings`, `candidate_files_and_siblings` (`sibling_matrix` with upgraded 3-field per-callsite `caller_role` & `target_callsites`), and `must_audit_candidates`.",
            ])
            if fv_tools:
                lines.append(
                    "   - Run `python3 /run/fv-tools/fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call). Use `fv.py z3-verify` only for crisp scalar `Mode-A` conflict checks (Z3 `NO_UPDATE` NEVER excludes `Mode-B`!)."
                )
    else:
        lines.extend([
            "1. **Read Task, Decompose `Target / Trigger / Expected` Clauses & Run Dual-Path Search First**",
            "   - Read `/task-input/task.md` completely and break the task into requirement clauses `C1..CK`, identifying for each clause: **`Target`** (modified symbol/module/hook), **`Trigger`** (exact input, pre-instantiated argument, call pattern, or config combination that activates the change), and **`Expected`** (changed outcome, merged setting, forwarded internal call, warning, or exception).",
            "   - **Two Independent Search Passes (Before Compiling Spec Card)**:",
            "     1. *Production path*: Locate target definitions, internal helper signatures, base classes/hooks, and config keys via `grep -RInE` / `sed` / `find`.",
            "     2. *Test path*: Search existing tests for `Target` AND `Trigger` via `python3 /workspace/test-intentions/read.py search --query <Target> --query <Trigger> --mode and --bounded` (plus `grep -RInE` across `tests/`), noting promising `path::symbol` candidates for `--observed-ids`. Never read `/run/fv-tools/fv.py` source.",
        ])
        if spec_compiler:
            lines.extend([
                "",
                "2. **Compile Clause-Structured `Target-Trigger-Expected` Spec Card (Zero Top-10 List)**",
                "   - Run `compile-spec-card --card-mode v46b` merging your `--observed-ids` with full-repo static callsite analysis:",
                f'     `python3 /run/fv-tools/fv.py compile-spec-card --card-mode v46b --repository /workspace --prod-symbols "<path::Class.method,...>" --triggers "<trigger terms/types>" --expected-terms "<expected assertion keywords>" --observed-ids "<path::symbol,...>" --planned-calls "<new syscalls/warnings>" --anchors "<symbols/versions>" --literal-phrases "<exact phrases separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`',
                "   - Inspect each clause's `clause_gap_type` (`DISCOVERY_GAP` vs `EXPANSION_GAP`), `strong_candidates` (`target_alignment`, `argument_binding`, `trigger_alignment`, `expected_alignment`, `existing_assertions`, `candidate_gaps`), `cross_file_base_suites`, `interception_hazards`, and `peer_module_relations`.",
                "   - If `pagination.truncated > 0` on any clause, page with `python3 /run/fv-tools/fv.py show-card --card /tmp/compiled_spec_card.json --cursor <NEXT_CURSOR>` (or `--clause C1 --expand-weak name_or_lexical_only`).",
            ])
            if fv_tools:
                lines.append(
                    "   - Run `python3 /run/fv-tools/fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call). Use `fv.py z3-verify` only for crisp scalar `Mode-A` conflict checks (Z3 `NO_UPDATE` NEVER excludes `Mode-B`!)."
                )

    lines.extend([
        "",
        "3. **Scaffold `detect-driven` Change & Optional `skip_specs`**",
        '   - Derive a concise kebab-case `<name>` and run: `openspec new change "<name>"` (auto-selects 3-node `schema: detect-driven`).',
        "   - Append `skip_specs: true` to `/workspace/openspec/changes/<name>/.openspec.yaml` ONLY when the task is purely mechanical maintenance with zero behavior, signature, gate, or coverage delta.",
        "",
        "4. **Write Concise `detect-driven` Artifacts (`proposal -> specs -> tasks`; NO `design`) & Batch-Save Decisions**",
        '   - **`proposal.md`**: Run `openspec instructions proposal --change "<name>" --json` and write `/workspace/openspec/changes/<name>/proposal.md`. On `1C_INFO_MISSING`, separate Verified Facts vs. Ambiguities and save an early revisable `contract.py save` checkpoint.'
        + (
            ""
            if arm == "A"
            else " If (and ONLY if) coverage-expansion intent AND multi-module/subsystem scope AND no single-method restriction all hold, include the compact Tier-1/Tier-2 homologous peer-module scope check so one discovered gap never narrows away structural peers."
        ),
        '   - **`specs/<capability>/spec.md`** (skip if `skip_specs: true`): Run `openspec instructions specs --change "<name>" --json` and write `### Requirement:` + `#### Scenario: WHEN / THEN` blocks for changed triggers, internal/public contracts, and paired negative/warning/marker branches (`Q3d`). Write a default-value scenario ONLY if the task itself changes a default value.',
    ])

    if arm == "B":
        lines.append(
            "   - **Clause Gap Resolution Before Finalizing Decisions**:\n"
            "     - **`DISCOVERY_GAP`** (no candidate executes `Target` + `Trigger`, e.g., only constructor tests found): Run **ONE targeted search** for the exact `Trigger` call pattern and expand matching test source!\n"
            "     - **`EXPANSION_GAP`** (existing test executes `Target` / partial `Trigger`, e.g. `target_alignment=RESOLVED`, `expected_alignment=NOT_ASSERTED`): Expand that method's full body via `read.py source` or `sed -n` and evaluate it as **primary positive evidence for `Mode-B` in-place expansion** (never assume `Target` call presence means the new requirement is already tested!)."
        )

    lines.extend([
        "   - **Single-Write Batch Decisions (`decisions.py save-batch`) & `tasks.md` Ledger**:",
        "     - Read full method bodies of close candidates in `/workspace`. Persist **ALL `selected` candidates** plus **genuinely source-expanded competitive exclusions** in ONE batch call (NEVER log unexpanded lexical/weak hits; no per-file or per-task count cap):",
        "       `python3 /run/sdd-public/decisions.py save-batch --directory /workspace/openspec/changes --repository /workspace <<'EOF'`",
        '       `[{"id": "path::TestCls.test_fn", "task_requirement": "C1 ...", "state": "selected", "edit_scope": "method_content", "method_edit_reason": "...", "support": ["..."], "against": [], "unknowns": [], "exposure": {"stage": "source_expanded", "refs": ["path:line"]}}]`',
        "       `EOF`",
        '     - Run `openspec instructions tasks --change "<name>" --json` and write `/workspace/openspec/changes/<name>/tasks.md` strictly as the **Candidate Audit Ledger**.',
    ])

    if spec_compiler:
        draft_example = (
            '{"candidates": [{"path": "...", "symbols": ["..."], "reason": "..."}]}'
            if arm == "A"
            else '{"candidates": [{"path": "...", "symbols": ["..."], "reason": "..."}], "clause_reviews": {"C1": "SELECTED"}}'
        )
        clause_note = (
            ""
            if arm == "A"
            else " (in `v4.6-B`, include `\"clause_reviews\": {\"C1\": \"SELECTED\" | \"NO_METHOD_EDIT\" | \"UNRESOLVED_AFTER_REVIEW\", ...}` covering every clause `C1..CK` in `/tmp/draft.json`; `resolve-draft` verifies all clauses and strips `clause_reviews` when writing `/tmp/resolved_draft.json`)"
        )
        lines.extend([
            "",
            "5. **MRO Auto-Resolution, Pre-Publish Verification, Contract Publish & Immediate Stop**",
            f"   - Write `{draft_example}` to `/tmp/draft.json`{clause_note} and run:",
            "     `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json --decisions-dir /workspace/openspec/changes`",
            "     `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`",
            "     `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`",
            '   - Once `finalize` returns `"status": "PUBLISHED"`, **STOP immediately** (zero post-publish commands).',
            "",
        ])
    else:
        lines.extend([
            "",
            "5. **Contract Publish & Immediate Stop**",
            "   - Save via `contract.py save --directory /workspace/openspec/changes`, run `contract.py finalize --directory /workspace/openspec/changes --repository /workspace`, and **STOP immediately** once `PUBLISHED`.",
            "",
        ])
    return "\n".join(lines)


def _render_v46_context_core(ablation: str) -> str:
    arm = normalize_v46_ablation(ablation)
    step2_block = (
        "## Step 2: Repo Implicit Constraints (`Q2a-Q2d`) via `compile-spec-card --card-mode v46a`\n"
        "- **`Q2a` `sibling_matrix` & 3-Field Callsite Binding**: Compare `@parametrize` tables, small files (`<=3` tests), or `Test*` classes using per-callsite `caller_role` (`RESOLVED_TARGET_CALLER_NONDEFAULT_ARGS`, `RESOLVED_TARGET_CALLER_EXPLICIT_ARGS`, `AMBIGUOUS_TARGET_CALLER__INSPECT_SOURCE`, `CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B`), `raises`, `warns`, and `unconstrained_mock`.\n"
        "- **`Q2b-Q2d` Gates, `Base*` & Couplings**: Check `filterwarnings=error`, `xfail_strict`, `@xfail`/`@skip`/`version_info` guards, cross-file `Base*` suites, `monkeypatch`/`mock.patch` interception hazards, `.__dict__`/`getmembers`, string paths, word-bounded `exact_phrase_hits`, and stem-paired suites."
        if arm == "A"
        else
        "## Step 2: `Target-Trigger-Expected` Clause Evidence (`compile-spec-card --card-mode v46b`)\n"
        "- **4D Alignment & 2-Type Gaps**: For each clause `C1..CK`, inspect `target_alignment` (`RESOLVED|AMBIGUOUS|UNRESOLVED`), per-callsite `argument_binding` (`EXPLICIT_POSITIONAL|EXPLICIT_KEYWORD|OMITTED_DEFAULT|UNPACKED_*|UNKNOWN`), `trigger_alignment`, and `expected_alignment` (`NOT_ASSERTED|PARTIALLY_ASSERTED|ALREADY_ASSERTED`).\n"
        "  - `DISCOVERY_GAP` (no test executes `Target`+`Trigger`, e.g. constructor-only hits) -> run **1 targeted search** for the `Trigger` callsite!\n"
        "  - `EXPANSION_GAP` (`Target=RESOLVED`, `Expected=NOT_ASSERTED` or `Trigger=PARTIAL`) -> expand full test source; missing expected assertion/trigger config on an existing behavior test is **primary evidence for `Mode-B` in-place expansion**!\n"
        "- **`Q2b-Q2d` Gates, `Base*`, Couplings & Conditional Peer Modules**: Check `filterwarnings=error`, `@xfail`/`version_info` guards, cross-file `Base*` suites, `monkeypatch`/mock couplings, and `exact_phrase_hits`. On coverage-expansion tasks spanning a multi-module family without single-method restriction, review Tier-1 (`shared_base_and_hook_override`) & Tier-2 (`shared_public_interface`) peers so one discovered gap never narrows away sibling modules."
    )
    empty_rule = (
        "Output `[]` ONLY if `0` `Mode-A` and `0` `Mode-B` owners exist after auditing `must_audit_candidates`."
        if arm == "A"
        else "Output `[]` ONLY when every clause `C1..CK` genuinely reaches `NO_METHOD_EDIT` or `UNRESOLVED_AFTER_REVIEW` (never pad bogus candidates)."
    )
    return (
        f"Follow `.agents/skills/openspec-propose/SKILL.md` in this non-interactive, read-only Detect stage (`v4.6-{arm}`, `schema: detect-driven`, 3 artifacts `proposal -> specs -> tasks`, no `design`). `/workspace` has NO Git index or `rg`: use `grep -RInE`, `find`, `python3`, and `/workspace/test-intentions/read.py` (never `git grep`/`git log`/`rg`).\n\n"
        "## Core Localization Iron Rules\n"
        "- **Anti-Offloading**: NEVER write \"add a new standalone test in implementation\" in `tasks.md` to justify `candidates: []`. Maintainers extend **existing** `@parametrize` tables, dedicated owner tests, Trigger-aligned behavior tests (`EXPANSION_GAP`), parallel partitioned `Test*` groups, `Base*` suites, `2-T1` test bodies/docstrings, or `@xfail`/version guards in place!\n"
        "- **Physical Identities, Internal Maintenance & Helper Boundary**: Every symbol must define `def test_*` in `path` (count `@parametrize` once; exclude `@fixture`/helpers, new/deleted tests, and moves/renames; cross-file inherited tests use `BaseFile::BaseClass.test_*`). **Preserved external behavior NEVER automatically implies `[]`**: still check internal signature/parameter-forwarding changes, direct internal calls, mock targets, exception regexes, and unconsolidated error branches inside existing test methods! If editing a shared helper/fixture alone suffices, exclude callers whose own bodies stay unchanged.\n\n"
        "## Step 1: Two-Stage Routing (Top of `proposal.md`)\n"
        "- **Stage-1 Completeness Route**: `1A_FULL_PROSE` (full `WHEN/THEN` delta + role/clause audit) | `1B_SHORT_ANCHORED` (read anchored base code & direct callers first) | `1C_INFO_MISSING` (separate Verified Facts vs. Ambiguities, save early `contract.py save` checkpoint; never default to `[]` when `2-T1`, literal phrases, or structural peers identify existing tests).\n"
        "- **Stage-2**: `2-P1` Behavioral | `2-P2` Structural/Internal-API | `2-T1` Standalone Test/Coverage Maintenance (search `tests/` directly!) | `2-T2` Infra/Config/Version.\n\n"
        f"{step2_block}\n\n"
        "## Step 3: Per-Clause Decision Matrix (`Mode-A / Mode-B / Mode-C` & Strict `Q3b-Q3d`)\n"
        "**Evaluate `Mode-A` and `Mode-B` per requirement clause**: finding a `Mode-A` conflict on one clause NEVER closes `Mode-B` in-place expansion on another clause!\n"
        "1. **`Mode-A` (Direct Conflict, Internal Signature/Mock Breakage, Warning Trigger, `2-T1`/Phrase Edit, or Coupling -> SELECT ALL)**:\n"
        "   Select **every** existing test method where: (i) an assertion, `raises(match=...)` regex, public/internal signature, forwarded parameter, or changed default conflicts; (ii) an input/`@parametrize` row triggers a new `Warning` without `pytest.warns`; (iii) `2-T1` or word-bounded `exact_phrase_hits` edits that test body/docstring/comment/literal; or (iv) `filterwarnings=error`, obsolete `@xfail`/`@skip`/version guard, `monkeypatch` target, unconstrained `Mock()` attribute read, string path, or `.__dict__` coupling fires.\n"
        "2. **`Mode-B` (Per-Clause In-Place Expansion & `2-T1` Coverage Gaps -> DEDICATED/TRIGGER OWNER OR PARALLEL GROUP)**:\n"
        "   Legacy assertions passing or Z3 `NO_UPDATE` NEVER excludes `Mode-B` (`Q3a`)! Select the dedicated symbol/Trigger owner or `@parametrize` table (especially methods already executing `Target`+`Trigger` but missing the new assertion/config), or parallel partitioned methods (sync+async, positive+negative `Q3d`); do not drag in unrelated rendering/feature siblings or dump whole files.\n"
        f"3. **Strict Per-Callsite `Q3b` & `Mode-C`**: Exclude a downstream caller via `Q3b` **ONLY** when `target_resolution == RESOLVED`, optional args are `OMITTED_DEFAULT`, and behavior/warnings are unchanged (NEVER auto-exclude `AMBIGUOUS`/`UNRESOLVED` receivers or explicit positional/keyword callers without inspecting source!). {empty_rule}\n"
    )


def _v46_rules(ablation: str) -> dict[str, list[str]]:
    arm = normalize_v46_ablation(ablation)
    if arm == "A":
        return {
            "proposal": [
                "Include `## Why & What Changes`, `## Routing & Bounded Scope`, `## Explicit PR Facts vs. Compiled Repo Implicit Constraints` (from `compile-spec-card`), and `## Capabilities`.",
            ],
            "specs": [
                "Write `### Requirement:` + `#### Scenario:` (`- **WHEN** ... - **THEN** ...`) citing concrete internal symbols, changed triggers, internal/public signatures, and paired negative/warning/marker branches (`Q3d`); write a default-value scenario ONLY if a default changes (`skip_specs: true` only for purely mechanical tasks).",
            ],
            "tasks": [
                "Persist `selected` + source-expanded competitive `excluded` records via `decisions.py save-batch`, write `tasks.md` as the **Candidate Audit Ledger**, then run `fv.py resolve-draft` -> `contract.py save` -> `contract.py finalize` and STOP immediately.",
            ],
        }
    return {
        "proposal": [
            "Decompose `C1..CK` (`Target / Trigger / Expected`), summarize clause `DISCOVERY_GAP` vs `EXPANSION_GAP` + `Q2a-Q2d` constraints, and add the Tier-1/Tier-2 homologous peer-module table ONLY when coverage-expansion + multi-module scope + no single-method restriction all hold.",
        ],
        "specs": [
            "Write `### Requirement:` + `#### Scenario:` (`- **WHEN** ... - **THEN** ...`) citing concrete internal symbols, exact Trigger configurations, internal/public signatures, and paired negative/warning/marker branches (`Q3d`); write a default-value scenario ONLY if a default changes.",
        ],
        "tasks": [
            "Resolve any `DISCOVERY_GAP` (1 targeted search) and `EXPANSION_GAP` (expand full source for `Mode-B`), batch-save decisions via `decisions.py save-batch`, record terminal status for every clause `C1..CK` in `tasks.md` and `/tmp/draft.json` `clause_reviews`, then run `fv.py resolve-draft` -> `contract.py save` -> `contract.py finalize` and STOP.",
        ],
    }


def _v46_tool_reminder(*, ablation: str, fv_tools: bool, spec_compiler: bool = True) -> str:
    if not fv_tools and not spec_compiler:
        return ""
    arm = normalize_v46_ablation(ablation)
    parts = ["## Tool Guardrails (`/run/fv-tools/fv.py` & `decisions.py save-batch` — never read `fv.py` source)"]
    if spec_compiler:
        if arm == "A":
            parts.append(
                "- Run `compile-spec-card --card-mode v46a` before `proposal.md`, batch-record decisions via `decisions.py save-batch`, and run `resolve-draft --decisions-dir /workspace/openspec/changes` before `contract.py save`."
            )
        else:
            parts.append(
                "- Search prod + tests first, run `compile-spec-card --card-mode v46b` (page via `fv.py show-card --cursor ...`), batch-record decisions via `decisions.py save-batch`, and pass `\"clause_reviews\"` in `/tmp/draft.json` to `resolve-draft --decisions-dir /workspace/openspec/changes` before `contract.py save`."
            )
    if fv_tools:
        parts.append(
            "- Run `mypy-diff` STRICTLY on typing/annotation/`mypy`/signature PRs (1 batched call); Z3 `NO_UPDATE` never excludes `Mode-B`."
        )
    return "\n".join(parts)


def render_openspec_v46_config_yaml(
    *,
    ablation: str = "B",
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    del repo_graph_on
    arm = normalize_v46_ablation(ablation)
    ctx = _render_v46_context_core(arm).rstrip()
    reminder = _v46_tool_reminder(ablation=arm, fv_tools=fv_tools, spec_compiler=spec_compiler)
    if reminder:
        ctx += "\n\n" + reminder
    doc = {
        "schema": DETECT_DRIVEN_SCHEMA_NAME,
        "context": ctx + "\n",
        "rules": _v46_rules(arm),
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 8200, f"v4.6-{arm} config.yaml exceeded 8,200 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v46_prompt_overlay(
    *,
    ablation: str = "B",
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    arm = normalize_v46_ablation(ablation)
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    title = (
        "OpenSpec-Routed v4.6-A (Common Engineering & Doctrine Base + Top-10 Must-Audit Control)"
        if arm == "A"
        else "OpenSpec-Routed v4.6-B (Target-Trigger-Expected Clause Evidence, 2-Type Gap Search & Per-Clause Completion)"
    )
    lines = [
        "",
        f"{title} workflow instructions:",
        "- Read `/task-input/task.md` completely and follow `.agents/skills/openspec-propose/SKILL.md` + `openspec/config.yaml` (`schema: detect-driven` has ONLY 3 artifacts: `proposal -> specs -> tasks`; `design` does NOT exist).",
        "- **No-Git-Index & Zero-Ceremony Rule**: `/workspace` has NO usable Git index or history — **NEVER run `git grep`, `git log`, `git status`, `git diff`, or `rg`**; use **`grep -RInE`**, **`find`**, **`python3`**, and **`/workspace/test-intentions/read.py`**. NEVER run `openspec context`, `openspec list`, `openspec schemas`, `openspec instructions design`, `openspec validate`, or repeated `openspec status` loops, and never read `/run/fv-tools/fv.py` source.",
    ]

    if arm == "A":
        if spec_compiler:
            lines.append(
                "- **Step A — Inspect Core Anchors & Compile Spec Card (`v46a`)**: Inspect 1-4 core files, then run ONE early call:\n"
                f'  `python3 /run/fv-tools/fv.py compile-spec-card --card-mode v46a --repository /workspace --prod-symbols "<comma-separated path::symbol>" --planned-calls "<newly added syscalls/warnings>" --anchors "<key symbols/versions>" --literal-phrases "<exact phrases/messages separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`'
            )
    else:
        lines.append(
            "- **Step A — Decompose `(Target, Trigger, Expected)` Clauses & Run Dual-Path Search First**: Extract each requirement clause `C1..CK` (`Target` symbol/hook, `Trigger` input/pre-instantiated arg/call/config condition, `Expected` outcome/warning/exception), then search (1) production definitions/signatures/hooks (`grep -RInE`/`sed`) and (2) existing tests executing `Target` + `Trigger` (`read.py search --query <Target> --query <Trigger> --mode and --bounded` and `grep -RInE` in `tests/`)."
        )
        if spec_compiler:
            lines.append(
                "- **Step B — Compile Clause-Structured Evidence Card (`v46b`, Zero Top-10 List)**: Merge your `--observed-ids` with full-repo static callsite analysis:\n"
                f'  `python3 /run/fv-tools/fv.py compile-spec-card --card-mode v46b --repository /workspace --prod-symbols "<path::symbol,...>" --triggers "<trigger terms/types>" --expected-terms "<expected outcome terms>" --observed-ids "<path::symbol,...>" --planned-calls "<new syscalls/warnings>" --anchors "<symbols/versions>" --literal-phrases "<exact phrases separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`\n'
                "  Page truncated strong candidates or weak buckets via `python3 /run/fv-tools/fv.py show-card --card /tmp/compiled_spec_card.json --cursor <NEXT_CURSOR>`. Act on the 2-type gap:\n"
                "  - `DISCOVERY_GAP` (no candidate executes `Target`+`Trigger`, e.g. constructor-only tests) -> run **ONE targeted search** for the `Trigger` call pattern!\n"
                "  - `EXPANSION_GAP` (existing test executes `Target`/partial `Trigger` with `expected_alignment=NOT_ASSERTED` or `PARTIALLY_ASSERTED`) -> expand its full method source and judge **`Mode-B` in-place expansion** (never mistake `Target` call presence for already-complete coverage!)."
            )

    if fv_tools:
        lines.append(
            "- Run `fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call), and `fv.py z3-verify` only for crisp scalar `Mode-A` conflicts (Z3 `NO_UPDATE` never excludes `Mode-B`)."
        )

    peer_line = (
        ""
        if arm == "A"
        else "  4. **Conditional Homologous Peer-Module Scope Rule**: ONLY when (i) coverage-expansion intent, AND (ii) multi-module/subsystem scope, AND (iii) no single-method restriction all hold, check Tier-1 (`shared_base_and_hook_override`) & Tier-2 (`shared_public_interface`) peers in `proposal.md` so one discovered gap never narrows away sibling modules (still enforce the shared-helper boundary).\n"
    )
    step_lbl = "Step B" if arm == "A" else "Step C"
    lines.append(
        f'- **{step_lbl} — 3-Node `detect-driven` Artifacts (`WHEN/THEN` Specs), Per-Clause `Mode-A/Mode-B` & Batch Decisions**: Scaffold via `openspec new change "<name>"` (`skip_specs: true` only if purely mechanical), write `proposal.md`, write `specs/<cap>/spec.md` (`### Requirement:` + `#### Scenario: WHEN / THEN` covering changed triggers, public/internal signatures, and paired negative/warning/marker branches `Q3d`; write a default-value scenario ONLY if a default changes), batch-save investigated decisions in ONE call via `decisions.py save-batch` (all `selected` + genuinely source-expanded competitive exclusions; never log unexpanded weak hits; no candidate count cap), and write `tasks.md`:\n'
        "  1. `Mode-A` (per clause): Select ALL conflicting assertions/`raises(match=...)`/signatures/changed-defaults, tests triggering a new `Warning` without `pytest.warns`, `2-T1` & word-bounded `exact_phrase_hits`, `@xfail`/version guards, `monkeypatch`/unconstrained-`Mock`/`__dict__`/string-path couplings, and internal signature/parameter-forwarding/mock-target maintenance even when external behavior is preserved.\n"
        "  2. `Mode-B` (per clause — a `Mode-A` hit on one clause NEVER closes `Mode-B` on another clause!): Select the dedicated symbol/Trigger owner or `@parametrize` table (or parallel partitioned group) for each uncovered clause/branch.\n"
        "  3. Strict Per-Callsite `Q3b`: Exclude via `Q3b` ONLY when `target_resolution == RESOLVED`, optional args are `OMITTED_DEFAULT`, and behavior/warnings stay unchanged (NEVER auto-exclude `AMBIGUOUS`/`UNRESOLVED` receivers or explicit positional/keyword args without reading source!).\n"
        + peer_line.rstrip("\n")
    )

    fin_lbl = "Step C" if arm == "A" else "Step D"
    if spec_compiler:
        if arm == "A":
            lines.append(
                f"- **{fin_lbl} — MRO Auto-Resolution & Immediate Finalize**: Write standard `contract.py` JSON to `/tmp/draft.json`, run `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json --decisions-dir /workspace/openspec/changes`, run `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`, run `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`, and **STOP immediately** once `PUBLISHED`!"
            )
        else:
            lines.append(
                f'- **{fin_lbl} — Per-Clause Review Verification, MRO Auto-Resolution & Immediate Finalize**: Write `/tmp/draft.json` with `{{"candidates": [...], "clause_reviews": {{"C1": "SELECTED" | "NO_METHOD_EDIT" | "UNRESOLVED_AFTER_REVIEW", ...}}}}` covering every clause `C1..CK`, run `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json --decisions-dir /workspace/openspec/changes`, run `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`, run `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`, and **STOP immediately** once `PUBLISHED`!'
            )
    else:
        lines.append(
            "- Call `contract.py finalize` BEFORE summarizing and **STOP immediately** once `PUBLISHED`."
        )
    return "\n".join(lines)
