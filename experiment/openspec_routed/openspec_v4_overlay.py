"""OpenSpec-Routed v4 config.yaml and Detect-stage prompt overlay.

Repository-agnostic (zero 10-repository name literals, `<= 9,200 B` YAML cap):
1. Automates `Q2` extraction via `fv.py compile-spec-card` (production AST auto-slicer +
   3-layer cross-file `RepoTestGraph`: `Base*` ancestor penetration, fixture/monkeypatch
   interception hazards, dynamic plugin stem aliases, and `sibling_matrix`).
2. Replaces misleading `NO_UPDATE` verdicts with `fv.py verify-assertions` tiered matching.
3. Eliminates same-class sibling FP bloat while preserving zero-shot recall via `fv.py audit-draft`:
   - Rule S1: Clause-level `MODE_A -> MODE_B` conflict-first short-circuiting on `1A_FULL_PROSE`.
   - Rule S2: `mode_b_cardinality_cap = 1` in large files (`>=5` tests) / classes (`>=4` methods).
   - Rule S3: `must_audit_candidates` empty-list guard + `Mode-C` `new_test_placement` sidecar.
"""
from __future__ import annotations

import yaml

OPENSPEC_V4_CONTEXT_CORE = """\
You are running OpenSpec in a non-interactive, read-only Detect stage. Your goal is to localize **existing repository test functions/methods** (`path::Class.method` or `path::function`) that must be modified for `/task-input/task.md`.

## Core Principles
- **Valid `testcase-v1` Identities**: Every predicted symbol MUST physically define `def test_*` in that exact file. When concrete test classes inherit shared `test_*` methods from a cross-file `Base*`/`*Mixin` class without overriding them, the valid ID is **`BaseFile::BaseClass.test_*`**!
- **Non-interactive**: Never ask questions; record assumptions in `proposal.md` and clear all `contract.py` `pending` items before `contract.py finalize`.

## Step 1: Two-Stage Routing & Atomic Clauses (`C1..Ck`)
1. **Stage-1 Completeness Route**:
   - `1A_FULL_PROSE` (7-10, D4=2): Complete contract; decompose behavior/API deltas into numbered atomic clauses `C1, C2, ...`; skip `design.md` unless multi-subsystem.
   - `1B_SHORT_ANCHORED` (5-6, D4=2): Inspect anchored base code & tests first; concise `proposal.md` + `tasks.md` (`skip_specs: true` if purely structural).
   - `1C_INFO_MISSING` (0-4 or D4<2): Separate Verified Facts vs. Ambiguities, lock bounded `Declared Scope`, accept both direct and indirect/contextual evidence inside scope, save early checkpoint, skip `design.md`.
2. **Stage-2 Evolution Route** (primary + optional secondary union):
   - `2-P1` Production Behavioral | `2-P2` Production Structural/API | `2-T1` Standalone Test Maintenance (search `tests/` directly!) | `2-T2` Adaptive Infra/Config/Version.

## Step 2: Implicit Constraints (`Q2a-Q2d`) & Sibling Gap Matrix
Extract four implicit signals missing from PR text:
- **`Q2a` Granularity & Sibling Matrix**: Check whether target test files use `@parametrize` tables, single-entry files (`<=3` tests), or large `Test*` classes, and compare sibling methods' covered `param_names`, `kw_args`, and `raises` side-by-side (`Q3c`).
- **`Q2b` Config Gates & Marker Reversals**: Check `filterwarnings=error`, `xfail_strict`, `mypy` overrides, `autouse` fixtures, and `@xfail(reason=...)` / `@skip*` / `version_info` guards matching target features or versions.
- **`Q2c` Cross-File `Base*` Suites, Monkeypatch Hazards & Introspection**: Follow cross-file `Base*` test inheritance to ancestor definitions; check tests whose `monkeypatch.setattr`/`mock.patch` intercepts syscalls/collaborators invoked by modified code; check `.__dict__` reflection, unconstrained `Mock()`, and string-literal dotted paths (`"pkg.mod..."`).
- **`Q2d` Registries & Plugin Stems**: Check aggregate config-dict/registry tests and stem-isomorphic unit/integration plugin tests.

## Step 3: Conflict-First Waterfall Decision Matrix (`MODE_A` -> `MODE_B` -> `MODE_C`)
Map every selected candidate to an atomic clause `Ci` and mode:
1. **`MODE_A` (Direct Conflict, `2-T1` Test Edit, or Gate/Interception Breakage -> SELECT ALL)**:
   Select every existing test method where: (i) an assertion, `raises(..., match=...)` regex, signature/return tuple, or changed default directly conflicts; (ii) `2-T1` directly refactors/types/fixes that test body; or (iii) `filterwarnings=error`, obsolete `@xfail`/`@skip`/version guard (`Q2b`), `monkeypatch` call-tracker collision, string module path, or `.__dict__` coupling (`Q2c`) breaks.
2. **`MODE_B` (Backward-Compatible In-Place Expansion -> FALLBACK WITH SHORT-CIRCUIT & 1-HOME CAP!)**:
   - **Rule S1 (Clause-Level Conflict-First Short-Circuit)**: On `1A_FULL_PROSE`, if clause `Ci` ALREADY has `>= 1` `MODE_A` conflicting test, **SHORT-CIRCUIT `MODE_B` OFF for `Ci`**! Do NOT add unconflicted sibling methods in the same class/file onto an already `MODE_A`-covered `1A` clause!
   - **Rule S2 (Large-Class 1-Home Cap & Existing-Symbol Gate)**: Activate `MODE_B` ONLY for a clause `Cj` with **`0` `MODE_A` hits** when the target symbol **already exists on `/workspace` (`base_sha`)** AND an existing `@parametrize` table, `Base*` compliance method, single-entry file (`<=2` tests), or exact `test_<modified_symbol>` canonical owner already tests that symbol's domain. In any file with `>= 5` tests or class with `>= 4` methods, select **AT MOST 1** `MODE_B` home per uncovered clause (using `sibling_matrix` gap `Q3c`; exclude unrelated callers keeping unchanged defaults `Q3b`). NEVER apply `MODE_B` to brand-new symbols absent on `base_sha` or `ATOMIC_SINGLE_SCENARIO` files where separate `def test_<case>()` functions test distinct narrow cases!
3. **`MODE_C` (Additive New Symbol or New Scenario Function -> `candidates: []` + `new_test_placement`)**:
   Output `[]` (and record `new_test_placement`: `target_file`, `target_class`, `suggested_name`, `rationale`) whenever `0` `MODE_A` conflicts exist AND either: (a) the PR adds a **brand-new class/function/method/parameter/option/route not yet defined or tested on `base_sha`**, or (b) the target test file uses `ATOMIC_SINGLE_SCENARIO` style (distinct single-purpose `def test_*()` methods rather than a shared `@parametrize` table) so developers add a new `def test_*` function instead of editing an existing one.
"""

OPENSPEC_V4_RULES: dict[str, list[str]] = {
    "proposal": [
        "Open `proposal.md` with `## Routing & Bounded Scope` (Stage-1 Route, Stage-2 Route, target production/config/test anchors).",
        "Include `## Explicit Facts vs. Compiled Repo Implicit Constraints` summarizing `Q2a-Q2d` evidence (cross-file `Base*` ancestors, `monkeypatch` hazards, config/`@xfail` gates, `sibling_matrix`).",
    ],
    "specs": [
        "Decompose behavioral/API/config requirements into numbered atomic clauses (`C1`, `C2`, ...) covering positive cases, preserved defaults (`Q3b`), and paired negative `raises`/warning cases (`Q3d`).",
        "Respect `skip_specs` when a task is purely structural `2-T1` test maintenance.",
    ],
    "design": [
        "Skip `openspec instructions design` and `design.md` by default (especially on `1B`, `1C`, or single-module tasks) to conserve rollout budget.",
    ],
    "tasks": [
        "Use `tasks.md` strictly as a **Clause-Mapped Candidate Audit Ledger** (`test_id` -> `Ci` -> `MODE_A` | `MODE_B` | `EXCLUDE`, citing `path:line` or `Base*`/gate evidence).",
        "Enforce Rule S1 (`1A` `MODE_A` short-circuits `MODE_B` on the same clause) and Rule S2 (`<=1` `MODE_B` canonical home in large files/classes); finalize via `contract.py finalize` and STOP immediately.",
    ],
}


def _v4_tool_context(*, fv_tools: bool, spec_compiler: bool, repo_graph_on: bool, short_circuit: bool) -> str:
    if not fv_tools and not spec_compiler and not short_circuit:
        return ""
    lines = ["## Automated Implicit-Constraint & Audit CLI (`/run/fv-tools/fv.py`)"]
    if spec_compiler:
        rg_flag = "" if repo_graph_on else " --no-repo-graph"
        lines.append(
            f"- **1. `compile-spec-card` (Run Early!)**: `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols \"<path::Class.method,...>\" --planned-calls \"<new syscalls/warnings>\" --anchors \"<symbols/versions>\" --paths \"<test globs>\" --stage1-route \"<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>\"{rg_flag}` -> writes `/tmp/compiled_spec_card.json` (`cross_file_base_suites`, `interception_hazards`, `marker_and_version_guards`, `sibling_matrix`, `mode_b_cardinality_cap`, `must_audit_candidates`)."
        )
        lines.append(
            "- **2. `verify-assertions`**: `python3 /run/fv-tools/fv.py verify-assertions --repository /workspace --tests \"<id1,id2>\" [--expect-exception Exc] [--sample-new-error-message \"...\"] [--changed-param p] [--new-warning W]` -> exact de-biased `DIRECT_CONFLICT_MODE_A` vs `LEGACY_ASSERTIONS_PASS__CHECK_MODE_B_IF_CLAUSE_UNCOVERED`."
        )
    if fv_tools:
        lines.append(
            "- **3. `mypy-diff` / `z3-verify`**: Run `mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched call); use `z3-verify` only for crisp scalar/boolean rules."
        )
    if short_circuit or spec_compiler:
        sc_flag = " --auto-prune-s1" if short_circuit else " --no-short-circuit"
        lines.append(
            f"- **4. `audit-draft` (Run Before `contract.py save`!)**: Write `/tmp/clause_ledger.json` (`stage1_route`, `selected: [{{test_id, clause_id, mode, reason}}]`, `excluded_must_audit`, `new_test_placement`) and run `python3 /run/fv-tools/fv.py audit-draft --repository /workspace --ledger /tmp/clause_ledger.json --out-draft /tmp/audited_draft.json{sc_flag}`, then `contract.py save < /tmp/audited_draft.json` and `contract.py finalize`!"
        )
    return "\n".join(lines)


def render_openspec_v4_config_yaml(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
    short_circuit: bool = True,
) -> str:
    ctx = OPENSPEC_V4_CONTEXT_CORE.rstrip()
    tool_ctx = _v4_tool_context(
        fv_tools=fv_tools,
        spec_compiler=spec_compiler,
        repo_graph_on=repo_graph_on,
        short_circuit=short_circuit,
    )
    if tool_ctx:
        ctx += "\n\n" + tool_ctx
    doc = {
        "schema": "spec-driven",
        "context": ctx + "\n",
        "rules": {k: list(v) for k, v in OPENSPEC_V4_RULES.items()},
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 9200, f"v4 config.yaml exceeded 9,200 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v4_prompt_overlay(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
    short_circuit: bool = True,
) -> str:
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    sc_flag = " --auto-prune-s1" if short_circuit else " --no-short-circuit"
    lines = [
        "",
        "OpenSpec-Routed v4 workflow instructions:",
        "- Read `/task-input/task.md` completely (including pre-PR Issues and Readiness Assessment) and follow `openspec/config.yaml`.",
        "- Inspect 1-4 primary production/config/test files first to lock concrete anchors (`path::Class.method` or `2-T1` test paths).",
    ]
    if spec_compiler:
        lines.append(
            f"- **Step A — Compile Implicit-Constraint Spec Card**: Run ONE early call:\n"
            f"  `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols \"<comma-separated path::symbol>\" --planned-calls \"<any newly added syscalls/warnings>\" --anchors \"<key symbols/versions>\" --paths \"<candidate test globs>\" --stage1-route \"<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>\"{rg_flag}`\n"
            "  Inspect `cross_file_base_suites` (remember: un-overridden inherited tests MUST use `BaseFile::BaseClass.test_*`!), `interception_hazards` (`monkeypatch`/`mock.patch` collisions), `marker_and_version_guards` (`@xfail`/`@skip`/`version_info`), `indirect_couplings`, and `candidate_files_and_siblings` (`sibling_matrix` + `mode_b_cardinality_cap`)."
        )
        lines.append(
            "- **Step B — Tiered Verification**: Use `fv.py verify-assertions --repository /workspace --tests \"<ids>\"` for exact exception/regex/param/warning/mock conflict checks (`DIRECT_CONFLICT_MODE_A` vs `LEGACY_ASSERTIONS_PASS__CHECK_MODE_B_IF_CLAUSE_UNCOVERED`)."
        )
    if fv_tools:
        lines.append(
            "- Use `fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched call), and `fv.py z3-verify` only on crisp scalar/boolean contracts."
        )
    lines.append(
        "- **Step C — Draft Concise OpenSpec Artifacts & Clause Ledger**: Skip `design.md` on `1B`/`1C`/single-module tasks. Number contract clauses `C1..Ck`. Apply:\n"
        "  1. `MODE_A`: Select ALL directly conflicting assertions/signatures/changed-defaults, `2-T1` test edits, and triggered `@xfail`/warning/`monkeypatch`/`__dict__`/string-path couplings.\n"
        "  2. `MODE_B` (Conflict-First Short-Circuit, Existing-Symbol Gate & 1-Home Cap): On `1A_FULL_PROSE`, if clause `Ci` already has `>=1` `MODE_A` test, **DO NOT select `MODE_B` siblings for `Ci`**. Activate `MODE_B` ONLY when `0` `MODE_A` hits exist AND the modified symbol already exists on `base_sha` with an existing `@parametrize` table, `Base*` compliance test, single-entry file (`<=2` tests), or exact `test_<modified_symbol>` canonical owner (`<=1` home in large files/classes).\n"
        "  3. `MODE_C` (`selected: []` + `new_test_placement`): Whenever `0` `MODE_A` hits exist AND either the PR introduces a brand-new symbol/option/feature absent on `base_sha` OR the target test file is `ATOMIC_SINGLE_SCENARIO` (separate `def test_<case>()` per feature/bugfix rather than a shared `@parametrize` table), output `selected: []` and fill `new_test_placement`."
    )
    if short_circuit or spec_compiler:
        lines.append(
            f"- **Step D — Pre-Finalize Deterministic Audit & Immediate Stop**: Write `/tmp/clause_ledger.json` (`{{\"stage1_route\": \"...\", \"selected\": [{{\"test_id\": \"...\", \"clause_id\": \"C1\", \"mode\": \"MODE_A|MODE_B\", \"reason\": \"...\"}}], \"excluded_must_audit\": [{{\"test_id\": \"...\", \"reason\": \"...\"}}], \"new_test_placement\": {{\"target_file\": \"...\", \"target_class\": \"...\", \"suggested_name\": \"...\", \"rationale\": \"...\"}}}}`), run:\n"
            f"  `python3 /run/fv-tools/fv.py audit-draft --repository /workspace --ledger /tmp/clause_ledger.json --out-draft /tmp/audited_draft.json{sc_flag}`\n"
            "  Resolve any reported violation, then `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/audited_draft.json` followed by `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`, and **STOP immediately** once `finalize` succeeds!"
        )
    else:
        lines.append(
            "- Call `contract.py finalize` BEFORE summarizing and **STOP immediately** once `finalize` succeeds."
        )
    return "\n".join(lines)
