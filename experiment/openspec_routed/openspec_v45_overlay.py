"""OpenSpec-Routed v4.5 (Detect-Driven 3-Node Schema + Cross-Stage Mode-A/B/C & WHEN/THEN Synthesis).

Synthesizes the empirical winners from the dual-model (`deepseek-flash` & `glm-5.3-flash`)
`v4.3` vs `v4.4` Active Dev 33 ablation study:
1. Retains `v4.4`'s native project-local 3-artifact `detect-driven` schema
   (`/workspace/openspec/schemas/detect-driven/schema.yaml`: `proposal -> specs -> tasks`),
   **physically deleting the `design` artifact node** (`0%` `instructions design` / `validate` /
   `status` ceremony overhead) and eliminating vanilla `spec-driven`'s contradictory greenfield
   instructions (`"Avoid internal class/function names"`, `"check design.md"`, `"openspec validate"`).
2. Restores `v4.3`'s **full cross-stage `Mode-A / Mode-B / Mode-C` & `Q2a-Q2d` localization doctrine**
   in both `prompt.txt` (Turn 0, before initial codebase exploration & `compile-spec-card`) and
   `openspec/config.yaml` (`proposal`, `specs`, and `tasks`), curing the premature scope narrowing
   and `-8` to `-12` True-Positive recall drop caused by `v4.4`'s deferred Just-In-Time stripping.
3. Restores structured **`### Requirement:` + multi-`#### Scenario: WHEN / THEN`** specification
   templates in `schemas/detect-driven/templates/spec.md`, upgraded for Detect to cite concrete
   internal symbols (`module::Class.method`), changed/warning/error branches (`Q3d`), and preserved
   default-argument frames (`Q3b`).
"""
from __future__ import annotations

import yaml

from .openspec_v44_overlay import DETECT_DRIVEN_SCHEMA_NAME

V45_PROPOSAL_TEMPLATE = """\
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
- `<capability-path>`: <!-- concise summary of changed/expanded contract covered in specs/<capability-path>/spec.md (or note skip_specs: true if purely structural) -->
"""

V45_SPEC_TEMPLATE = """\
## ADDED / MODIFIED Requirements

### Requirement: <!-- concrete contract name citing exact internal module::Class.method, parameter, or setting -->
<!-- Normative behavior/interface/typing/deprecation contract using SHALL/MUST and citing concrete internal symbols -->

#### Scenario: <!-- primary changed behavior, new option/branch, or warning trigger -->
- **WHEN** <!-- exact input, call signature, @parametrize case, or configuration trigger -->
- **THEN** <!-- required return value, side effect, or newly emitted Warning class -->

#### Scenario: <!-- paired exception/regex, marker reversal, or edge branch (Q3d) -->
- **WHEN** <!-- invalid/legacy boundary input or obsolete @xfail/@skip/version guard condition -->
- **THEN** <!-- exact raised Exception & match regex, warning-as-error gate, or re-enabled assertion outcome -->

#### Scenario: <!-- preserved default-argument frame (Q3b) -->
- **WHEN** <!-- incidental downstream callers invoke the symbol with unchanged default arguments -->
- **THEN** <!-- existing default behavior remains unchanged so non-owner default callers need no edits -->
"""

V45_TASKS_TEMPLATE = """\
## Existing Test Candidate Audit Ledger

- [x] `path/to/test_file.py::TestClass.test_method` -> `DIRECT_SYMBOL_OWNER` -> `SELECT Mode-A | SELECT Mode-B | EXCLUDE` -> <!-- path:line, Base* MRO, @parametrize, warning/gate, or Q3b default-caller evidence -->
"""

V45_PROPOSAL_INSTRUCTION = """\
Create `proposal.md` establishing WHY & WHAT changes, locking the Two-Stage Route (`1A|1B|1C` x `2-P1|2-P2|2-T1|2-T2`), and aligning explicit `/task-input/task.md` facts with `Q2a-Q2d` repository implicit constraints from `fv.py compile-spec-card` (run `compile-spec-card` BEFORE writing `proposal.md`!).
- List every capability whose behavior, signature, warning, typing, or edge-case coverage is affected under `## Capabilities` (each becomes `specs/<capability-path>/spec.md`), keeping `Mode-A` conflicts/warnings/couplings and `Mode-B` dedicated per-symbol owners in scope from the start.
- Only when a change has zero observable contract delta (purely structural `2-T1` test maintenance or non-behavioral `1B`), set `skip_specs: true` in `.openspec.yaml`.
"""

V45_SPECS_INSTRUCTION = """\
Create `specs/<capability-path>/spec.md` defining detailed `### Requirement:` blocks (using SHALL/MUST) and `#### Scenario:` blocks (`- **WHEN** ... - **THEN** ...`) for every capability listed in `proposal.md`.
- **DO Cite Concrete Internal Symbols**: Explicitly name exact internal modules, classes, methods, parameters, fixtures, config keys, exceptions, `raises(..., match=...)` patterns, and `Warning` classes (internal refactorings, deprecations, typing, and config contracts are first-class in Detect).
- **Unpack All Branches (`WHEN / THEN`)**: Write separate `#### Scenario:` blocks for (1) each changed behavior, new parameter/branch, or newly triggered `Warning` (`Mode-A` & `Mode-B`), (2) paired negative/exception/marker-reversal branches (`Q3d`), and (3) preserved default-argument behavior (`Q3b`) so dedicated `Mode-B` symbol owners are captured while incidental unchanged-default callers are excluded.
"""

V45_TASKS_INSTRUCTION = """\
Create `tasks.md` strictly as the **Existing Test Candidate Audit Ledger** over existing `/workspace` tests — NEVER write implementation build tasks and NEVER write "add a new standalone test in implementation" to justify `candidates: []`!
- Audit every close candidate from `/workspace`, `must_audit_candidates`, and `sibling_matrix` (`- [x] path::symbol -> caller_role -> SELECT Mode-A | SELECT Mode-B | EXCLUDE -> path:line/Base*/gate evidence`).
- Apply `Mode-A` (select ALL conflicting assertions/signatures/defaults, newly triggered warnings without `pytest.warns`, `2-T1` & word-bounded `exact_phrase_hits` in test bodies/docstrings/comments/literals, and `@xfail`/`monkeypatch`/unconstrained-`Mock`/`__dict__`/string-path couplings), `Mode-B` (select dedicated `DIRECT_SYMBOL_OWNER` / `@parametrize` owners and symmetric parallel partitioned groups — passing legacy assertions or Z3 `NO_UPDATE` NEVER excludes `Mode-B`!), and `Q3b-Q3d` caller-role precision.
"""


def render_v45_detect_driven_schema_files() -> dict[str, str]:
    """Return relative paths under `/workspace/openspec/schemas/detect-driven/` -> file text for v4.5."""
    schema_doc = {
        "name": DETECT_DRIVEN_SCHEMA_NAME,
        "version": 1,
        "description": "Detect-dedicated 3-artifact workflow (proposal -> specs [WHEN/THEN] -> tasks; zero design node)",
        "artifacts": [
            {
                "id": "proposal",
                "generates": "proposal.md",
                "description": "Motivation, two-stage routing, bounded scope, capabilities, and explicit PR facts vs. Q2a-Q2d repo implicit constraints",
                "template": "proposal.md",
                "instruction": V45_PROPOSAL_INSTRUCTION,
                "requires": [],
            },
            {
                "id": "specs",
                "generates": "specs/**/*.md",
                "description": "Concrete symbol-level Requirements and WHEN/THEN Scenarios covering changed, error/warning (Q3d), and preserved-default (Q3b) branches",
                "template": "spec.md",
                "instruction": V45_SPECS_INSTRUCTION,
                "requires": ["proposal"],
            },
            {
                "id": "tasks",
                "generates": "tasks.md",
                "description": "Existing Test Candidate Audit Ledger applying Mode-A, Mode-B, and Q3b-Q3d role precision",
                "template": "tasks.md",
                "instruction": V45_TASKS_INSTRUCTION,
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
        "templates/proposal.md": V45_PROPOSAL_TEMPLATE,
        "templates/spec.md": V45_SPEC_TEMPLATE,
        "templates/tasks.md": V45_TASKS_TEMPLATE,
    }


def render_openspec_v45_propose_skill_md(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    """Render Detect-dedicated `.agents/skills/openspec-propose/SKILL.md` for v4.5."""
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    lines = [
        "---",
        "name: openspec-propose",
        "description: Non-interactive Detect-stage OpenSpec workflow (`detect-driven`: proposal -> specs -> tasks, no design artifact) for localizing existing repository test functions/methods.",
        "allowed-tools: Bash(openspec:*)",
        "license: MIT",
        "compatibility: Requires openspec CLI.",
        "metadata:",
        "  author: openspec",
        '  version: "1.0-detect-v4.5"',
        '  generatedBy: "1.12.0"',
        "---",
        "",
        "Propose and audit an existing-test localization change in a **non-interactive, read-only Detect sandbox** using the 3-artifact **`detect-driven` schema (`proposal -> specs -> tasks`; there is NO `design` artifact)**.",
        "",
        "## Hard Sandbox & Zero-Ceremony Rules",
        "- **Read-only & non-interactive**: Do NOT edit project code/tests, do NOT run test runners (`pytest`/`unittest`/`tox`), and NEVER ask the user clarifying questions (record bounded assumptions in `proposal.md`).",
        "- **Zero redundant OpenSpec CLI ceremony**: Local OpenSpec root is `/workspace/openspec` (writable planning directory `/workspace/openspec/changes`). **NEVER run** `openspec context`, `openspec store`, `openspec list`, `openspec schemas`, `openspec instructions design`, `openspec validate`, or repeated `openspec status` loops.",
        "- **No disk self-rereads**: Do NOT `cat`/`sed` `proposal.md` or `spec.md` back from disk right after writing them in this session.",
        "",
        "## Unified 5-Step Detect Execution Spine",
        "",
        "1. **Read Task & Lock Base Anchors**",
        "   - Read `/task-input/task.md` completely (PR text, `Referenced Pre-PR Issues`, and `Requirement Readiness Assessment` route: `1A_FULL_PROSE` | `1B_SHORT_ANCHORED` | `1C_INFO_MISSING`).",
        "   - Inspect 1-4 core production/config/test files via `grep`/`sed` and `/workspace/test-intentions/read.py` (`search --query <TERM> --bounded`, `show '<ID>' --bounded`, `source '<ID>' --repository /workspace --bounded`). For `2-T1` test/docstring/coverage tasks, search `tests/` directly. Never read `/run/fv-tools/fv.py` source code.",
    ]
    if spec_compiler:
        lines.extend([
            "",
            "2. **Compile Objective Implicit-Constraint Spec Card (Before Drafting Proposal)**",
            "   - Run ONE early call:",
            f'     `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols "<path::Class.method,...>" --planned-calls "<new syscalls/warnings>" --anchors "<symbols/versions>" --literal-phrases "<exact phrases separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`',
            "   - Inspect `exact_phrase_hits`, `cross_file_base_suites` (`BaseFile::BaseClass.test_*`), `interception_hazards`, `marker_and_version_guards`, `indirect_couplings`, `candidate_files_and_siblings` (`sibling_matrix` with `caller_role`, `raises`, `warns`, `kw_args`, `unconstrained_mock`), and `must_audit_candidates`.",
        ])
        if fv_tools:
            lines.append(
                "   - Run `python3 /run/fv-tools/fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call). Use `fv.py z3-verify` only for crisp scalar `Mode-A` conflict checks (Z3 `NO_UPDATE` NEVER excludes `Mode-B`!)."
            )
    else:
        lines.extend([
            "",
            "2. **Audit Base Implicit Constraints**",
            "   - Inspect candidate test granularity, repository warning/marker gates, cross-file `Base*` inheritance, and `monkeypatch`/mock couplings.",
        ])
        if fv_tools:
            lines.append(
                "   - Run `fv.py mypy-diff` strictly on typing/annotation/`mypy`/signature PRs (1 batched `--paths` call)."
            )

    lines.extend([
        "",
        "3. **Scaffold `detect-driven` Change & Optional `skip_specs`**",
        '   - Derive a concise kebab-case `<name>` and run: `openspec new change "<name>"` (auto-selects 3-node `schema: detect-driven`).',
        "   - If the task is purely structural `2-T1` test maintenance or a non-behavioral `1B` change with no observable contract delta, append `skip_specs: true` to `/workspace/openspec/changes/<name>/.openspec.yaml`.",
        "",
        "4. **Write Concise `detect-driven` Artifacts (`proposal -> specs -> tasks`; NO `design`)**",
        '   - **`proposal.md`**: Run `openspec instructions proposal --change "<name>" --json`, apply `context`/`instruction`/`rules` without copying them verbatim, and write `/workspace/openspec/changes/<name>/proposal.md` (`## Why & What Changes`, `## Routing & Bounded Scope`, `## Explicit PR Facts vs. Compiled Repo Implicit Constraints`, `## Capabilities`). On `1C_INFO_MISSING`, separate Verified Facts vs. Ambiguities and save an early revisable `contract.py save` checkpoint.',
        '   - **`specs/<capability>/spec.md`** (skip if `skip_specs: true` is set): Run `openspec instructions specs --change "<name>" --json` and write structured `### Requirement:` + `#### Scenario:` (`- **WHEN** ... - **THEN** ...`) blocks citing concrete internal symbols, changed/warning/error branches (`Q3d`), and preserved defaults (`Q3b`).',
        "   - **Candidate Evidence & `tasks.md` Audit Ledger** (there is NO `design.md` step):",
        "     - Verify close candidate test bodies in `/workspace`. Record investigated candidates via `python3 /run/sdd-public/decisions.py save --directory /workspace/openspec/changes --repository /workspace` (exact JSON fields: `id`, `task_requirement`, `state` in `selected|excluded|pending`, `edit_scope` in `method_content|helper_only|test_identity_change|new_test|unknown`, `method_edit_reason`, `support`/`against`/`unknowns` each a list of `<=3` strings, `exposure` as `{\"stage\": \"source_expanded|complete_result|name_only\", \"refs\": [\"path:line\"]}`; note `selected` requires `edit_scope=\"method_content\"` and non-empty `support`).",
        '     - Run `openspec instructions tasks --change "<name>" --json` and write `/workspace/openspec/changes/<name>/tasks.md` strictly as the **Candidate Audit Ledger** over existing repository tests (`- [x] path::symbol -> caller_role -> SELECT Mode-A | SELECT Mode-B | EXCLUDE -> path:line evidence`).',
    ])

    if spec_compiler:
        lines.extend([
            "",
            "5. **MRO Auto-Resolution, Contract Publish & Immediate Stop**",
            '   - Write standard `contract.py` JSON (`{"candidates": [{"path": "...", "symbols": ["..."], "reason": "..."}]}`) to `/tmp/draft.json` and run:',
            "     `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json`",
            "     `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`",
            "     `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`",
            '   - Once `finalize` returns `"status": "PUBLISHED"`, **STOP immediately** (do NOT run `openspec validate`, `openspec status`, or any extra shell commands).',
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


OPENSPEC_V45_CONTEXT_CORE = """\
Follow `.agents/skills/openspec-propose/SKILL.md` in this non-interactive, read-only Detect stage (`schema: detect-driven`, 3 artifacts `proposal -> specs -> tasks`, no `design`) to localize **existing repository test functions/methods** (`path::Class.method` or `path::function`) whose own bodies or decorators must change for `/task-input/task.md`.

## Core Localization Iron Rules
- **Anti-Offloading**: NEVER write "add a new standalone test in implementation" in `tasks.md` to justify `candidates: []`. Maintainers extend **existing** `@parametrize` tables, dedicated owner tests (`test_<symbol>`), parallel partitioned `Test*` groups, compliance `Base*` suites, `2-T1` test bodies/docstrings, or `@xfail`/version guards in place!
- **Physical Identities & Helper Boundary**: Every symbol must define `def test_*` in `path` (count `@parametrize` once; exclude `@fixture`/helpers, new/deleted tests, and test moves/renames). Un-overridden inherited tests from a cross-file `Base*` class use **`BaseFile::BaseClass.test_*`** (auto-resolved by `fv.py resolve-draft`). If editing a shared helper/fixture alone suffices, do NOT select callers whose own bodies stay unchanged.

## Step 1: Two-Stage Routing (Top of `proposal.md`)
1. **Stage-1 Completeness Route**:
   - `1A_FULL_PROSE` (7-10, D4=2): Full `WHEN/THEN` contract delta + implicit-constraint & role-based update audit.
   - `1B_SHORT_ANCHORED` (5-6, D4=2): Read anchored base code & direct test callers first; concise `proposal.md` + `tasks.md` (`skip_specs: true` if purely structural).
   - `1C_INFO_MISSING` (0-4 or D4<2): Separate Verified Facts vs. Ambiguities, lock bounded `Declared Scope`, accept Direct (`path:line`) and Indirect/Contextual (inheritance/fixture/parametrization/suite-idiom) evidence inside scope, and save an early `contract.py save` checkpoint. Never default to `[]` when `2-T1`, literal phrases, or anchors identify existing tests.
2. **Stage-2 Evolution Route**: `2-P1` Behavioral | `2-P2` Structural/API | `2-T1` Standalone Test Maintenance (search `tests/` & literal phrases directly!) | `2-T2` Infra/Config/Version.

## Step 2: Repo Implicit Constraints (`Q2a-Q2d`) via `compile-spec-card`
- **`Q2a` `sibling_matrix`**: Compare `@parametrize` tables, small files (`<=3` tests), or `Test*` classes and each sibling's `caller_role`, `param_names`, `kw_args`, `raises`, `warns`, and `unconstrained_mock`.
- **`Q2b` Gates & Guards**: Check `filterwarnings=error`, `xfail_strict`, `mypy`, `autouse` fixtures, and `@xfail(reason=...)`/`@skip*`/`version_info` guards matching target symbols/versions.
- **`Q2c` `Base*`, Interception & Couplings**: Follow cross-file `Base*` suites; check `monkeypatch`/`mock.patch` intercepting collaborators called by modified code; check `.__dict__`/`getmembers`, unconstrained `Mock()` truthy reads, string paths (`"pkg.mod..."`), and word-bounded `exact_phrase_hits`.
- **`Q2d` Registries & Stems**: Check aggregate config/registry tests and stem-paired unit + CLI/integration suites.

## Step 3: Three-Mode Decision Matrix (`Mode-A / Mode-B / Mode-C` & `Q3a-Q3d`)
1. **`Mode-A` (Direct Conflict, Warning Trigger, `2-T1`/Phrase Edit, or Coupling -> SELECT ALL)**:
   Select **every** existing test method where: (i) an assertion, `raises(..., match=...)` regex, signature/return, or changed default conflicts; (ii) an input or `@parametrize` row triggers a newly added `Warning` without `pytest.warns` (even via a higher-level caller); (iii) **`2-T1`** or **`exact_phrase_hits`** edits/types/refactors/updates that test body/docstring/comment/literal (for editorial/typo/acronym PRs, word-bounded matches in test docstrings/comments/literals ARE valid targets alongside docs); or (iv) `filterwarnings=error`, obsolete `@xfail`/`@skip`/version guard, `monkeypatch` hazard, unconstrained `Mock()` truthy read, string path, or `.__dict__` coupling fires.
2. **`Mode-B` (In-Place Expansion & `2-T1` Coverage Gaps -> PER-SYMBOL OWNER, PARALLEL GROUP WHEN PARTITIONED)**:
   Legacy assertions passing or Z3 `NO_UPDATE` NEVER excludes `Mode-B` (`Q3a`)!
   - **Per-Symbol Dedicated Owner**: Select the dedicated `DIRECT_SYMBOL_OWNER` / `@parametrize` owner for **each** modified production symbol/method; when one dedicated method in a file already owns that symbol's validation/error/option contract, do NOT drag in non-owner rendering/feature siblings or out-of-scope interfaces, and never dump entire test files!
   - **Parallel Partitioned Group**: Select **multiple `Mode-B` methods** in a file/class when no single umbrella method owns the contract and parallel methods symmetrically partition it (e.g., sync+async pairs, positive+negative `raises` pairs `Q3d`, or type-partitioned siblings).
   - **`2-T1` Coverage Gaps (Unchanged Production Code)**: For test-coverage expansion tasks, compare untested module branches (e.g. `*_async` or fallbacks) against `tests/` and select existing canonical tests covering baseline/sync counterparts — NEVER return `[]` merely because production code is unchanged!
3. **Precision (`Q3b-Q3d`) & `Mode-C` (`[]`)**: Exclude `CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B` downstream callers keeping unchanged defaults (when triggering no new warning), narrow `test_*_issue_123` checks, and out-of-scope interfaces. Output `[]` ONLY if `0` `Mode-A` and `0` `Mode-B` owners exist after auditing `must_audit_candidates`.
"""

OPENSPEC_V45_RULES: dict[str, list[str]] = {
    "proposal": [
        "Include `## Why & What Changes`, `## Routing & Bounded Scope`, `## Explicit PR Facts vs. Compiled Repo Implicit Constraints` (from `compile-spec-card`), and `## Capabilities`.",
    ],
    "specs": [
        "Write `### Requirement:` + `#### Scenario:` (`- **WHEN** ... - **THEN** ...`) citing concrete internal symbols, changed/warning branches, paired error/marker cases (`Q3d`), and preserved defaults (`Q3b`); set `skip_specs: true` in `.openspec.yaml` only for purely structural `2-T1` tasks.",
    ],
    "tasks": [
        "Write `tasks.md` strictly as a **Candidate Audit Ledger** over existing tests (`- [x] path::symbol -> caller_role -> SELECT Mode-A | SELECT Mode-B | EXCLUDE -> path:line/Base*/gate evidence`), then run `fv.py resolve-draft` -> `contract.py save` -> `contract.py finalize` and STOP immediately.",
    ],
}


def _v45_tool_reminder(*, fv_tools: bool, spec_compiler: bool = True) -> str:
    if not fv_tools and not spec_compiler:
        return ""
    parts = ["## Tool Guardrails (`/run/fv-tools/fv.py` — see `SKILL.md`, never read `fv.py` source)"]
    if spec_compiler:
        parts.append(
            "- Run `compile-spec-card` before `proposal.md` and `resolve-draft` before `contract.py save` (auto-resolves `ChildFile::ChildClass.test_*` -> `BaseFile::BaseClass.test_*`)."
        )
    if fv_tools:
        parts.append(
            "- Run `mypy-diff` STRICTLY on typing/annotation/`mypy`/signature PRs (1 batched call); Z3 `NO_UPDATE` never excludes `Mode-B`."
        )
    return "\n".join(parts)


def render_openspec_v45_config_yaml(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    del repo_graph_on
    ctx = OPENSPEC_V45_CONTEXT_CORE.rstrip()
    reminder = _v45_tool_reminder(fv_tools=fv_tools, spec_compiler=spec_compiler)
    if reminder:
        ctx += "\n\n" + reminder
    doc = {
        "schema": DETECT_DRIVEN_SCHEMA_NAME,
        "context": ctx + "\n",
        "rules": {k: list(v) for k, v in OPENSPEC_V45_RULES.items()},
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 7500, f"v4.5 config.yaml exceeded 7,500 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v45_prompt_overlay(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    lines = [
        "",
        "OpenSpec-Routed v4.5 (3-Node Detect-Driven Schema + Full Cross-Stage Doctrine & WHEN/THEN Specs) workflow instructions:",
        "- Read `/task-input/task.md` completely and follow `.agents/skills/openspec-propose/SKILL.md` + `openspec/config.yaml` (`schema: detect-driven` has ONLY 3 artifacts: `proposal -> specs -> tasks`; `design` does NOT exist).",
        "- **Zero-Ceremony OpenSpec Rule**: NEVER run `openspec context`, `openspec list`, `openspec schemas`, `openspec instructions design`, `openspec validate`, or repeated `openspec status` loops. Inspect 1-4 core files first (never read `/run/fv-tools/fv.py` source).",
    ]
    if spec_compiler:
        lines.append(
            "- **Step A — Compile Implicit-Constraint Spec Card**: Run ONE early call:\n"
            f'  `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols "<comma-separated path::symbol>" --planned-calls "<newly added syscalls/warnings>" --anchors "<key symbols/versions>" --literal-phrases "<exact phrases/messages separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`'
        )
    if fv_tools:
        lines.append(
            "- Run `fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call), and `fv.py z3-verify` only for crisp scalar `Mode-A` conflicts (Z3 `NO_UPDATE` never excludes `Mode-B`)."
        )
    lines.append(
        '- **Step B — 3-Node `detect-driven` Artifacts (`WHEN/THEN` Specs) & `Mode-A / Mode-B` Role Precision**: Scaffold via `openspec new change "<name>"` (append `skip_specs: true` to `.openspec.yaml` for purely structural `2-T1` or non-behavioral `1B`), write `proposal.md`, write `specs/<cap>/spec.md` using `### Requirement:` + `#### Scenario: WHEN / THEN` (citing concrete internal symbols, changed/warning/error branches `Q3d`, and preserved defaults `Q3b`), and write `tasks.md` strictly as the **Candidate Audit Ledger** (there is NO `design` node; never offload to future new tests):\n'
        "  1. `Mode-A`: Select ALL conflicting assertions/`raises(match=...)`/signatures/changed-defaults, tests or `@parametrize` rows triggering a newly added `Warning` without `pytest.warns`, `2-T1` & word-bounded `exact_phrase_hits` in test code/docstrings/comments/literals, and `@xfail`/`monkeypatch`/unconstrained-`Mock`/`__dict__`/string-path couplings.\n"
        "  2. `Mode-B`: Select the dedicated `DIRECT_SYMBOL_OWNER` / `@parametrize` owner for **each** modified production symbol/method (do not drag in non-owner siblings or dump entire files); select multiple parallel methods when symmetrically partitioning a contract; for `2-T1` coverage-gap tasks (unchanged production code), select existing canonical tests covering baseline/sync counterparts.\n"
        "  3. `caller_role` Precision (`Q3b/Q3c`): Exclude `CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B` downstream callers keeping unchanged defaults (when triggering no new warning), narrow `test_*_issue_123` checks, and out-of-scope interfaces."
    )
    if spec_compiler:
        lines.append(
            "- **Step C — MRO Auto-Resolution & Immediate Finalize**: Write standard `contract.py` JSON to `/tmp/draft.json`, run `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json`, run `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`, run `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`, and **STOP immediately** once `PUBLISHED`!"
        )
    else:
        lines.append(
            "- Call `contract.py finalize` BEFORE summarizing and **STOP immediately** once `PUBLISHED`."
        )
    return "\n".join(lines)
