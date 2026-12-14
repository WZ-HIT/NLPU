"""OpenSpec-Routed v4.4 (Detect-Driven Custom Schema & Just-In-Time Instructions).

Repository-agnostic (zero 10-repository name literals, zero `design` artifact node):
1. Uses OpenSpec 1.12.0's official highest-priority project-local schema mechanism
   (`/workspace/openspec/schemas/detect-driven/schema.yaml` + `templates/*.md`) without modifying
   a single byte of the OpenSpec CLI binary:
   - Physically deletes the `design` artifact node from the workflow DAG (`proposal -> specs -> tasks`),
     eliminating `missingDeps: ["design"]` warnings and any possibility of `design.md` distraction.
   - Replaces vanilla `spec-driven`'s contradictory built-in instructions/templates (which ordered
     "Avoid in specs: Internal class/function names", "check design.md", "ask the user", and
     greenfield implementation task checklists) with pure Detect-native instructions and templates.
2. Eliminates the 3x `context` echo amplifier via Just-In-Time (JIT) stage partitioning:
   - Shrinks global `openspec/config.yaml` `context` by ~88% (`<= 1,000 B`) to hold only universal
     Detect invariants (`Anti-Offloading`, `Physical testcase-v1 Identities`, `Stage-1/Stage-2 summary`).
   - Delivers Stage-1/Stage-2 routing & `Q2a-Q2d` implicit-constraint extraction rules ONCE at
     `openspec instructions proposal`.
   - Delivers internal-symbol atomic contract decomposition (`C1, C2...`, `Q3b`, `Q3d`) ONCE at
     `openspec instructions specs`.
   - Delivers the complete `Mode-A / Mode-B / Mode-C` & `Q3a-Q3d` role-based test-selection matrix
     ONCE right at `openspec instructions tasks` when populating the Candidate Audit Ledger.
"""
from __future__ import annotations

import yaml

DETECT_DRIVEN_SCHEMA_NAME = "detect-driven"

DETECT_PROPOSAL_TEMPLATE = """\
## Routing & Bounded Scope
- **Stage-1 Completeness Route**: `1A_FULL_PROSE | 1B_SHORT_ANCHORED | 1C_INFO_MISSING`
- **Stage-2 Evolution Route**: `2-P1 | 2-P2 | 2-T1 | 2-T2`
- **Bounded Target Anchors**: <!-- concrete modified production/config/test files & symbols -->

## Explicit PR Facts vs. Compiled Repo Implicit Constraints
- **Explicit PR Facts**: <!-- verified requirements from /task-input/task.md; separate Verified Facts vs. Ambiguities if 1C -->
- **Compiled Repo Implicit Constraints (`Q2a-Q2d`)**: <!-- findings from compile-spec-card: exact_phrase_hits, cross_file_base_suites, interception_hazards, repo_gates, marker_and_version_guards, sibling_matrix roles -->
"""

DETECT_SPEC_TEMPLATE = """\
## Atomic Contract Clauses

- **C1 (Changed Behavior / Structural / Test Contract)**: <!-- cite exact internal module/class/method, trigger input, and required output/exception/warning/type delta -->
- **C2 (Preserved Default Frame `Q3b` & Paired Exception/Warning `Q3d`)**: <!-- unchanged default-argument behavior preserved vs. paired negative raises/warns or marker reversal -->
"""

DETECT_TASKS_TEMPLATE = """\
## Existing Test Candidate Audit Ledger

- [x] `path/to/test_file.py::TestClass.test_method` | role=`DIRECT_SYMBOL_OWNER` | verdict=`SELECT Mode-A | SELECT Mode-B | EXCLUDE` | evidence=`path/to/test_file.py:LINE` — <!-- concise conflict, dedicated in-place owner, or Q3b default-caller exclusion proof -->
"""

DETECT_PROPOSAL_INSTRUCTION = """\
Draft `proposal.md` to lock routing scope and align explicit PR statements with repository implicit constraints compiled by `fv.py compile-spec-card` (run `compile-spec-card` BEFORE writing `proposal.md`!).

1. **Two-Stage Adaptive Routing**:
   - **Stage-1 Completeness Route**:
     - `1A_FULL_PROSE` (score 7-10, D4=2): Full contract delta + implicit-constraint & role-based update audit.
     - `1B_SHORT_ANCHORED` (score 5-6, D4=2): Read anchored base source & direct test callers first (base code acts as the concrete spec); set `skip_specs: true` in `.openspec.yaml` if purely structural.
     - `1C_INFO_MISSING` (score 0-4 or D4<2): Explicitly separate Verified Facts vs. Ambiguities, lock a bounded `Declared Scope` whitelist, accept both Direct (`path:line`) and Indirect/Contextual (inheritance/fixture/parametrization/suite-idiom) evidence inside scope, and save an early revisable `contract.py save` checkpoint. Never default to `[]` when `2-T1`, literal phrases, or anchors identify existing tests.
   - **Stage-2 Evolution Route** (primary + optional secondary union):
     - `2-P1` Production Behavioral | `2-P2` Production Structural/API | `2-T1` Standalone Test Maintenance (search `tests/` & literal phrases directly without a production detour; set `skip_specs: true` if purely structural!) | `2-T2` Infra/Config/Version.

2. **Compile & Record Repo Implicit Constraints (`Q2a-Q2d`)**:
   - **`Q2a` Granularity & `sibling_matrix`**: Check `@parametrize` tables, small files (`<=3` tests), or `Test*` classes and each sibling's `caller_role`, `param_names`, `kw_args`, `raises`, `warns`, and `unconstrained_mock`.
   - **`Q2b` Gates & Guards**: Check `filterwarnings=error`, `xfail_strict`, `mypy`, `autouse` fixtures, and `@xfail(reason=...)`/`@skip*`/`version_info` guards matching target symbols or versions.
   - **`Q2c` `Base*` Suites, Interception & Couplings**: Follow cross-file `Base*` test inheritance (`BaseFile::BaseClass.test_*`); check `monkeypatch.setattr`/`mock.patch` intercepting collaborators called by modified code; check `.__dict__`/`getmembers` reflection, unconstrained `Mock()` truthy reads, string module paths (`"pkg.mod..."`), and word-bounded `exact_phrase_hits`.
   - **`Q2d` Registries & Stems**: Check aggregate config/registry tests and stem-paired unit + CLI/integration plugin suites.
"""

DETECT_SPECS_INSTRUCTION = """\
Draft `specs/<capability>/spec.md` defining concise numbered atomic contract clauses (`C1`, `C2`, ...) that determine which existing repository tests must be updated.

- **Cite Concrete Internal Symbols**: DO cite exact internal modules, classes, methods, parameters, fixtures, config keys, exceptions, warnings, and `path:line` anchors (internal refactorings, deprecations, typing, and config changes are first-class contracts in Detect).
- **Separate Changed vs. Preserved Frame Cases**:
  - Explicitly state changed inputs, return values, `raises(..., match=...)` patterns, newly emitted `Warning` classes, or marker/gate reversals.
  - Explicitly state preserved default-argument behaviors (`Q3b`) so incidental downstream callers keeping unchanged defaults are not over-selected, and pair positive behavior clauses with negative exception/warning clauses (`Q3d`).
"""

DETECT_TASKS_INSTRUCTION = """\
Draft `tasks.md` strictly as the **Existing Test Candidate Audit Ledger** — NEVER write implementation build steps and NEVER write "add a new standalone test in implementation" to justify `candidates: []`!

Evaluate every close candidate test from `/workspace` and `sibling_matrix` using the **Three-Mode Decision Matrix (`Mode-A / Mode-B / Mode-C` & `Q3a-Q3d`)**:

1. **`Mode-A` (Direct Conflict, Warning Trigger, `2-T1`/Phrase Edit, or Coupling -> SELECT ALL MATCHING)**:
   Select **every** existing test method where:
   - (i) An assertion, `raises(..., match=...)` regex, signature/return, or changed default directly conflicts;
   - (ii) An existing test input or `@parametrize` row triggers a newly added `Warning` (e.g. `DeprecationWarning` on legacy/non-string args) without `pytest.warns` — even via a higher-level caller;
   - (iii) **`2-T1`** or **`exact_phrase_hits`** edits, types, refactors, or updates that test body/docstring/comment/literal (for editorial/typo/acronym PRs, word-bounded matches in test docstrings/comments/literals ARE valid in-scope targets alongside docs); or
   - (iv) `filterwarnings=error`, obsolete `@xfail`/`@skip`/version guard, `monkeypatch` collaborator collision, unconstrained `Mock()` truthy read, string module path, or `.__dict__` coupling fires.

2. **`Mode-B` (In-Place Expansion & `2-T1` Coverage Gaps -> PER-SYMBOL DEDICATED OWNER, PARALLEL GROUP WHEN PARTITIONED)**:
   **IRON RULE (`Q3a`)**: Legacy assertions passing or Z3 `NO_UPDATE` NEVER excludes `Mode-B`!
   - **Per-Symbol Dedicated Owner**: Select the dedicated `DIRECT_SYMBOL_OWNER` / `@parametrize` owner for **each** modified production symbol/method; within a file, when one dedicated method already owns that symbol's validation/error/option contract, do NOT drag in non-owner rendering/feature siblings or out-of-scope interfaces, and never dump entire test files indiscriminately!
   - **Parallel Partitioned Group**: Select **multiple `Mode-B` methods** in a file/class when no single umbrella method owns the contract and parallel methods symmetrically partition it (e.g., sync+async pairs, positive+negative `raises` pairs `Q3d`, or type-partitioned siblings).
   - **`2-T1` Coverage Gaps (Unchanged Production Code)**: When asked to improve/expand test coverage for an existing module, compare untested module branches (e.g. `*_async` or fallbacks) against `tests/` and select existing canonical tests covering the baseline/sync counterparts — NEVER return `[]` merely because production behavior is unchanged!

3. **Precision (`Q3b-Q3d`) & `Mode-C` (`[]`)**:
   - Exclude `CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B` downstream callers keeping unchanged defaults (when triggering no new warning), narrow historical bug checks (`test_*_issue_123`), shared-helper-only callers whose own test method body needs no edit, and out-of-scope interfaces.
   - Output `[]` ONLY if `0` `Mode-A` and `0` `Mode-B` owners exist after auditing `must_audit_candidates`.
"""


def render_detect_driven_schema_files() -> dict[str, str]:
    """Return relative paths under `/workspace/openspec/schemas/detect-driven/` -> file text."""
    schema_doc = {
        "name": DETECT_DRIVEN_SCHEMA_NAME,
        "version": 1,
        "description": "Detect-dedicated 3-artifact localization workflow (proposal -> specs -> tasks; zero design node)",
        "artifacts": [
            {
                "id": "proposal",
                "generates": "proposal.md",
                "description": "Two-stage routing, bounded scope, and explicit PR facts vs. compiled repo implicit constraints",
                "template": "proposal.md",
                "instruction": DETECT_PROPOSAL_INSTRUCTION,
                "requires": [],
            },
            {
                "id": "specs",
                "generates": "specs/**/*.md",
                "description": "Numbered atomic contract deltas (citing concrete internal symbols) and preserved default frame cases",
                "template": "spec.md",
                "instruction": DETECT_SPECS_INSTRUCTION,
                "requires": ["proposal"],
            },
            {
                "id": "tasks",
                "generates": "tasks.md",
                "description": "Existing Test Candidate Audit Ledger applying Mode-A, Mode-B, and Q3b-Q3d role precision",
                "template": "tasks.md",
                "instruction": DETECT_TASKS_INSTRUCTION,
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
        "templates/proposal.md": DETECT_PROPOSAL_TEMPLATE,
        "templates/spec.md": DETECT_SPEC_TEMPLATE,
        "templates/tasks.md": DETECT_TASKS_TEMPLATE,
    }


def render_openspec_v44_propose_skill_md(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    """Render Detect-dedicated `.agents/skills/openspec-propose/SKILL.md` for 3-node `detect-driven` schema."""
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
        '  version: "1.0-detect-v4.4"',
        '  generatedBy: "1.12.0"',
        "---",
        "",
        "Localize existing repository test functions/methods (`path::Class.method` or `path::function`) in a **non-interactive, read-only Detect sandbox** using the 3-artifact **`detect-driven` schema (`proposal -> specs -> tasks`; there is NO `design` artifact)**.",
        "",
        "## Hard Sandbox & Zero-Ceremony Rules",
        "- **Read-only & non-interactive**: Do NOT edit project code/tests, do NOT run test runners (`pytest`/`unittest`/`tox`), and NEVER ask the user clarifying questions (record bounded assumptions in `proposal.md`).",
        "- **Zero redundant OpenSpec CLI ceremony**: Local root is `/workspace/openspec` (writable planning home `/workspace/openspec/changes`). **NEVER run** `openspec context`, `openspec store`, `openspec list`, `openspec schemas`, `openspec instructions design`, `openspec validate`, or `openspec status` polling loops.",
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
            "2. **Compile Objective Implicit-Constraint Spec Card (Before `proposal.md`)**",
            "   - Run ONE early call:",
            f'     `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols "<path::Class.method,...>" --planned-calls "<new syscalls/warnings>" --anchors "<symbols/versions>" --literal-phrases "<exact phrases separated by |>" --paths "<candidate test globs>" --stage1-route "<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>"{rg_flag}`',
            "   - Review `exact_phrase_hits`, `cross_file_base_suites` (`BaseFile::BaseClass.test_*`), `interception_hazards`, `marker_and_version_guards`, `indirect_couplings`, `candidate_files_and_siblings` (`sibling_matrix` with `caller_role`, `raises`, `warns`, `kw_args`, `unconstrained_mock`), and `must_audit_candidates`.",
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
        '   - Derive a concise kebab-case `<name>` and run: `openspec new change "<name>"` (auto-selects `schema: detect-driven`).',
        "   - If the task is purely structural `2-T1` test maintenance or a non-behavioral `1B` change with no observable contract delta, append `skip_specs: true` to `/workspace/openspec/changes/<name>/.openspec.yaml`.",
        "",
        "4. **Write the `detect-driven` Artifacts (Stage-Specific Rules Arrive Just-In-Time via `openspec instructions`)**",
        '   - **`proposal.md`**: Run `openspec instructions proposal --change "<name>" --json`, follow its `instruction`/`rules`/`template`, and write `/workspace/openspec/changes/<name>/proposal.md`. On `1C_INFO_MISSING`, save an early revisable `contract.py save` checkpoint.',
        '   - **`specs/<capability>/spec.md`** (skip if `skip_specs: true` is set): Run `openspec instructions specs --change "<name>" --json` and write concise atomic clauses (`C1`, `C2`, ...).',
        "   - **Candidate Evidence & `tasks.md` Audit Ledger** (there is NO `design` artifact):",
        "     - Inspect close candidate test bodies in `/workspace`. Record investigated candidates via `python3 /run/sdd-public/decisions.py save --directory /workspace/openspec/changes --repository /workspace` (`id`, `task_requirement`, `state` in `selected|excluded|pending`, `edit_scope` in `method_content|helper_only|test_identity_change|new_test|unknown`, `method_edit_reason`, `support`/`against`/`unknowns` each a list of `<=3` strings, `exposure` as `{\"stage\": \"source_expanded|complete_result|name_only\", \"refs\": [\"path:line\"]}`; `selected` requires `edit_scope=\"method_content\"` and non-empty `support`).",
        '     - Run `openspec instructions tasks --change "<name>" --json` (delivers the full `Mode-A / Mode-B / Mode-C` & `Q3` selection matrix) and write `/workspace/openspec/changes/<name>/tasks.md`.',
    ])

    if spec_compiler:
        lines.extend([
            "",
            "5. **MRO Auto-Resolution, Contract Publish & Immediate Stop**",
            '   - Write standard `contract.py` JSON (`{"candidates": [{"path": "...", "symbols": ["..."], "reason": "..."}]}`) to `/tmp/draft.json` and run:',
            "     `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json`",
            "     `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`",
            "     `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`",
            '   - Once `finalize` returns `"status": "PUBLISHED"`, **STOP immediately** (zero extra shell commands).',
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


OPENSPEC_V44_MINIMAL_GLOBAL_CONTEXT = """\
Non-interactive, read-only Detect stage (`detect-driven`: `proposal -> specs -> tasks`, no `design`). Follow `.agents/skills/openspec-propose/SKILL.md`.
- **Anti-Offloading**: NEVER offload to hypothetical future tests in `tasks.md` to justify `[]`; extend existing `@parametrize` tables, dedicated owners, parallel `Test*` groups, `Base*` suites, `2-T1` bodies/docstrings, or `@xfail`/version guards in place.
- **Physical Identities**: Every symbol must define `def test_*` in `path` (`BaseFile::BaseClass.test_*` for un-overridden cross-file `Base*` tests via `fv.py resolve-draft`; exclude `@fixture`/helpers, new/deleted/moved tests, and shared-helper-only callers).
- **Stage-1 Completeness Route**: `1A_FULL_PROSE` | `1B_SHORT_ANCHORED` | `1C_INFO_MISSING` x **Stage-2**: `2-P1` | `2-P2` | `2-T1` | `2-T2`.
"""


def render_openspec_v44_config_yaml(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    """Render ultra-slim JIT `openspec/config.yaml` (`<= 1,600 B` total, `context <= 1,000 B`)."""
    del repo_graph_on
    ctx = OPENSPEC_V44_MINIMAL_GLOBAL_CONTEXT.rstrip()
    assert len(ctx.encode("utf-8")) <= 1000, f"v4.4 global context exceeded 1,000 B: {len(ctx.encode('utf-8'))}"

    proposal_rules = [
        "Run `fv.py compile-spec-card` BEFORE writing `proposal.md` and pair PR facts against compiled `Q2a-Q2d` implicit constraints."
        if spec_compiler
        else "Ground bounded scope and `Q2a-Q2d` repository implicit constraints before inspecting test bodies.",
    ]
    if fv_tools:
        proposal_rules.append(
            "Run `fv.py mypy-diff` STRICTLY on typing/annotation/`mypy`/signature PRs (1 batched `--paths` call)."
        )

    specs_rules = [
        "Cite concrete internal modules/classes/methods/lines in `C1, C2...` clauses; append `skip_specs: true` to `.openspec.yaml` when purely structural `2-T1` or non-behavioral `1B`.",
    ]

    tasks_rules = [
        "Record every close existing test candidate with its `caller_role`, `Mode-A | Mode-B | EXCLUDE` verdict, and `path:line` or `Base*`/gate evidence (Z3 `NO_UPDATE` never excludes `Mode-B`).",
        (
            "Export selected candidates to `/tmp/draft.json`, run `fv.py resolve-draft` -> `contract.py save` -> `contract.py finalize`, and STOP immediately once `PUBLISHED`."
            if spec_compiler
            else "Save via `contract.py save`, run `contract.py finalize`, and STOP immediately once `PUBLISHED`."
        ),
    ]

    doc = {
        "schema": DETECT_DRIVEN_SCHEMA_NAME,
        "context": ctx + "\n",
        "rules": {
            "proposal": proposal_rules,
            "specs": specs_rules,
            "tasks": tasks_rules,
        },
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 1800, f"v4.4 JIT config.yaml exceeded 1,800 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v44_prompt_overlay(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    lines = [
        "",
        "OpenSpec-Routed v4.4 (Detect-Driven Schema & Just-In-Time Instructions) workflow:",
        "- Read `/task-input/task.md` completely and follow `.agents/skills/openspec-propose/SKILL.md` (`schema: detect-driven` has ONLY 3 artifacts: `proposal -> specs -> tasks`; `design` does NOT exist).",
        "- **Zero-Ceremony Rule**: NEVER run `openspec context`, `openspec list`, `openspec schemas`, `openspec instructions design`, `openspec validate`, or `openspec status` loops. Inspect 1-4 core files first (never read `/run/fv-tools/fv.py` source).",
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
        '- **Step B — `detect-driven` Artifacts & Just-In-Time `Mode-A / Mode-B` Audit**: Run `openspec new change "<name>"` (append `skip_specs: true` to `.openspec.yaml` if purely structural `2-T1` or non-behavioral `1B`), then run `openspec instructions proposal|specs|tasks --change "<name>" --json` to receive stage-specific Detect instructions & templates (`tasks` delivers the full `Mode-A / Mode-B / Mode-C` & `Q3` role-precision matrix for the Candidate Audit Ledger).'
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
