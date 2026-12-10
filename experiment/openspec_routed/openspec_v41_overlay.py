"""OpenSpec-Routed v4.1 (Detect-Dedicated) config.yaml and Detect-stage prompt overlay.

Repository-agnostic (zero 10-repository name literals, `<= 9,200 B` YAML cap):
1. Restores `v3`'s Anti-Offloading Iron Rule and removes `new_test_placement` distraction to
   focus 100% on localizing existing repository test functions/methods (`Detect` F1 & F2).
2. Preserves `v4`'s 3-layer cross-file `RepoTestGraph`, 1-hop production AST auto-slicer, and
   upgraded `compile-spec-card` (`exact_phrase_hits` + objective `sibling_matrix` with `caller_role`).
3. Eliminates the two false recall brakes of `v4.0`:
   - Removes `mode_b_cardinality_cap = 1` and bypassed `C1/C2` clause short-circuiting, replacing
     arbitrary per-file count caps with AST `caller_role` (`Q3b` downstream default-caller pruning).
   - Retires standalone `verify-assertions` (`LEGACY_ASSERTIONS_PASS` bias), folding objective
     `raises(match)`, `warns`, `kw_args`, and `unconstrained_mock` facts into `sibling_matrix`.
4. Replaces custom `/tmp/clause_ledger.json` + `audit-draft` with zero-friction `fv.py resolve-draft`
   over standard `contract.py` JSON, deterministically auto-resolving cross-file `Base*` inherited
   `ChildFile::ChildClass.test_*` -> `BaseFile::BaseClass.test_*`.
"""
from __future__ import annotations

import yaml

OPENSPEC_V41_CONTEXT_CORE = """\
You are running OpenSpec in a non-interactive, read-only Detect stage. Your SOLE goal is to localize **existing repository test functions/methods** (`path::Class.method` or `path::function`) modified for `/task-input/task.md`.

## Core Localization Rules (Read First)
- **Never offload testing onto hypothetical future functions**: Do NOT write "add a new standalone test in implementation" in `tasks.md` to justify `candidates: []`. Maintainers extend **existing** `@parametrize` tables, canonical owner tests (`test_<symbol>`), cohesive `Test*` classes, compliance `Base*` suites, `2-T1` test bodies/docstrings, or `@xfail`/version guards in place!
- **Physical `testcase-v1` Identities**: Every predicted symbol must physically define `def test_*` in that file. Un-overridden inherited tests from a cross-file `Base*` class use **`BaseFile::BaseClass.test_*`** (`fv.py resolve-draft` auto-resolves `ChildFile::ChildClass.test_*` -> `BaseFile::BaseClass.test_*`).
- **Non-interactive**: Never ask questions; note ambiguities in `proposal.md` and clear all `contract.py` `pending` items before `finalize`.

## Step 1: Two-Stage Routing (Top of `proposal.md`)
1. **Stage-1 Completeness Route**:
   - `1A_FULL_PROSE` (7-10, D4=2): Full contract delta + implicit-constraint & update-mode audit; skip `design.md` unless multi-subsystem.
   - `1B_SHORT_ANCHORED` (5-6, D4=2): Read anchored base code & nearby tests first; concise `proposal.md` + `tasks.md` (`skip_specs: true` if structural).
   - `1C_INFO_MISSING` (0-4 or D4<2): Separate Verified Facts vs. Ambiguities, lock bounded `Declared Scope`, accept Direct (`path:line`) and Indirect/Contextual (inheritance/fixture/parametrization/suite-idiom) evidence inside scope, save early checkpoint, skip `design.md`. Never default to `[]` when `2-T1`, literal phrases, or anchors identify existing tests.
2. **Stage-2 Evolution Route**: `2-P1` Behavioral | `2-P2` Structural/API | `2-T1` Standalone Test Maintenance (search `tests/` & literal phrases directly!) | `2-T2` Infra/Config/Version.

## Step 2: Repo Implicit Constraints (`Q2a-Q2d`) via `compile-spec-card`
- **`Q2a` Granularity & `sibling_matrix`**: Compare `@parametrize` tables, small files (`<=3` tests), or `Test*` classes and each sibling's `caller_role`, `param_names`, `kw_args`, `raises`, `warns`, and `unconstrained_mock`.
- **`Q2b` Gates & Marker Reversals**: Check `filterwarnings=error`, `xfail_strict`, `mypy`, `autouse` fixtures, and `@xfail(reason=...)` / `@skip*` / `version_info` guards matching target symbols/versions.
- **`Q2c` `Base*` Suites, Interception Hazards & Couplings**: Follow cross-file `Base*` inheritance; check `monkeypatch.setattr`/`mock.patch` intercepting collaborators called by modified code; check `.__dict__`/`getmembers`, unconstrained `Mock()`, string paths (`"pkg.mod..."`), and `exact_phrase_hits`.
- **`Q2d` Registries & Stem Suites**: Check aggregate config/registry tests and stem-matched unit + CLI/integration plugin suites.

## Step 3: Three-Mode Decision Matrix (`Mode-A / Mode-B / Mode-C` & Precision `Q3a-Q3d`)
1. **`Mode-A` (Direct Conflict, Warning Trigger, `2-T1`/Phrase Edit, or Coupling -> SELECT ALL MATCHING)**:
   Select **every** existing test method where: (i) an assertion, `raises(..., match=...)` regex, signature/return, or changed default conflicts; (ii) an existing test input or `@parametrize` row triggers a newly added `Warning` (e.g. `DeprecationWarning` on legacy/non-string args) without `pytest.warns` — even via a higher-level caller; (iii) **`2-T1`** or **`exact_phrase_hits`** directly edits/types/refactors/updates that test body/docstring/string (for literal wording/acronym fixes, match ONLY the exact target phrase/case rule without speculative expansion); or (iv) `filterwarnings=error`, obsolete `@xfail`/`@skip`/version guard, `monkeypatch` hazard, unconstrained `Mock()` truthy read, string path, or `.__dict__` coupling fires.
2. **`Mode-B` (In-Place Expansion & `2-T1` Coverage Gaps -> DEDICATED OWNER FIRST, PARALLEL GROUP WHEN PARTITIONED)**:
   Legacy assertions passing or Z3 `NO_UPDATE` NEVER excludes `Mode-B` (`Q3a`)!
   - **Dedicated Owner Sufficiency**: When an edge-case fix, validation error, or option is already owned by **one dedicated contract method** in the target file (e.g., an argument-validation / error-contract test or `@parametrize` table), select **that dedicated owner alone** — do NOT drag in positive rendering/feature siblings or interfaces outside the declared PR scope!
   - **Parallel Partitioned Group (No 1-Method Cap)**: Select **multiple `Mode-B` methods** in a file/class when no single umbrella method owns the contract and parallel methods symmetrically partition it (e.g., sync+async pairs or baseline functions all covering sync paths while omitting an async counterpart).
   - **`2-T1` Coverage Improvement (Unchanged Production Code)**: When asked to *improve/expand test coverage* for an existing module, compare its untested methods/branches (e.g. `*_async` or fallback paths) against `tests/` and select the existing canonical tests covering the baseline/sync counterparts — NEVER return `[]` merely because production behavior is unchanged!
3. **Precision (`Q3b-Q3c`) & `Mode-C` (`[]`)**: Exclude `CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B` downstream callers keeping unchanged defaults (when triggering no new warning), narrow historical bug checks (`test_*_issue_123`), and out-of-scope interfaces. Output `[]` ONLY if `0` `Mode-A` and `0` `Mode-B` owners exist.
"""

OPENSPEC_V41_RULES: dict[str, list[str]] = {
    "proposal": [
        "Open `proposal.md` with `## Routing & Bounded Scope` (Stage-1 Completeness Route, Stage-2 Route, target production/config/test anchors).",
        "Include `## Explicit Facts vs. Compiled Repo Implicit Constraints` summarizing `compile-spec-card` findings (`exact_phrase_hits`, `cross_file_base_suites`, `interception_hazards`, `marker_and_version_guards`, `sibling_matrix` roles).",
    ],
    "specs": [
        "Write concise atomic contract clauses (`C1`, `C2`, ...) covering changed cases, preserved defaults (`Q3b`), paired exception/warning cases (`Q3d`), and marker/gate reversals.",
        "Respect `skip_specs` when a task is purely structural `2-T1` test maintenance.",
    ],
    "design": [
        "Skip `openspec instructions design` and `design.md` by default (especially on `1B`, `1C`, or single-module tasks) to conserve rollout budget.",
    ],
    "tasks": [
        "Use `tasks.md` strictly as a **Candidate Audit Ledger** over existing repository tests (`path::symbol` -> `caller_role` -> `SELECT Mode-A` | `SELECT Mode-B` | `EXCLUDE`, citing `path:line` or `Base*`/gate evidence) — NEVER write 'add a new test in implementation'.",
        "Run `fv.py resolve-draft` on `/tmp/draft.json`, pipe `/tmp/resolved_draft.json` to `contract.py save`, run `contract.py finalize`, and STOP immediately.",
    ],
}


def _v41_tool_context(*, fv_tools: bool, spec_compiler: bool = True, repo_graph_on: bool = True) -> str:
    if not fv_tools and not spec_compiler:
        return ""
    lines = ["## Static Implicit-Constraint & Identity CLI (`/run/fv-tools/fv.py` — do NOT read `fv.py` source)"]
    if spec_compiler:
        rg_flag = "" if repo_graph_on else " --no-repo-graph"
        lines.append(
            f"- **1. `compile-spec-card` (Run Early!)**: `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols \"<path::Class.method,...>\" --planned-calls \"<new syscalls/warnings>\" --anchors \"<symbols/versions>\" --literal-phrases \"<exact phrases separated by |>\" --paths \"<test globs>\" --stage1-route \"<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>\"{rg_flag}` -> emits `exact_phrase_hits`, `cross_file_base_suites`, `interception_hazards`, `marker_and_version_guards`, `indirect_couplings`, `candidate_files_and_siblings` (`sibling_matrix` with `caller_role`, `raises`, `warns`, `kw_args`, `unconstrained_mock`), and `must_audit_candidates`."
        )
    if fv_tools:
        lines.append(
            "- **2. `mypy-diff` / `z3-verify`**: Run `mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call). Use `z3-verify` only for scalar `Mode-A` conflict checks — Z3 `NO_UPDATE` NEVER excludes `Mode-B`!"
        )
    if spec_compiler:
        lines.append(
            "- **3. `resolve-draft` (Before `contract.py save`!)**: Write standard `contract.py` JSON (`{\"candidates\": [{\"path\": \"...\", \"symbols\": [\"...\"], \"reason\": \"...\"}]}`) to `/tmp/draft.json`, run `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json` (auto-resolves inherited `ChildFile::ChildClass.test_*` -> `BaseFile::BaseClass.test_*`), then `contract.py save < /tmp/resolved_draft.json` and `contract.py finalize`!"
        )
    return "\n".join(lines)


def render_openspec_v41_config_yaml(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    ctx = OPENSPEC_V41_CONTEXT_CORE.rstrip()
    tool_ctx = _v41_tool_context(
        fv_tools=fv_tools,
        spec_compiler=spec_compiler,
        repo_graph_on=repo_graph_on,
    )
    if tool_ctx:
        ctx += "\n\n" + tool_ctx
    doc = {
        "schema": "spec-driven",
        "context": ctx + "\n",
        "rules": {k: list(v) for k, v in OPENSPEC_V41_RULES.items()},
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 9200, f"v4.1 config.yaml exceeded 9,200 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v41_prompt_overlay(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    rg_flag = "" if repo_graph_on else " --no-repo-graph"
    lines = [
        "",
        "OpenSpec-Routed v4.1 (Detect-Dedicated) workflow instructions:",
        "- Read `/task-input/task.md` completely (including Referenced Pre-PR Issues and Readiness Assessment) and follow `openspec/config.yaml`.",
        "- Inspect 1-4 primary production/config/test files (or search `test-intentions/read.py` / `tests/` directly for `2-T1` test/docstring tasks) to lock concrete anchors. Never waste tokens reading `/run/fv-tools/fv.py` source code.",
    ]
    if spec_compiler:
        lines.append(
            f"- **Step A — Compile Objective Implicit-Constraint Spec Card**: Run ONE early call:\n"
            f"  `python3 /run/fv-tools/fv.py compile-spec-card --repository /workspace --prod-symbols \"<comma-separated path::symbol>\" --planned-calls \"<newly added syscalls/warnings>\" --anchors \"<key symbols/versions>\" --literal-phrases \"<exact phrases/messages separated by |>\" --paths \"<candidate test globs>\" --stage1-route \"<1A_FULL_PROSE|1B_SHORT_ANCHORED|1C_INFO_MISSING>\"{rg_flag}`\n"
            "  Inspect `exact_phrase_hits` (exact case-sensitive matches in test code/docstrings/comments/strings), `cross_file_base_suites` (`BaseFile::BaseClass.test_*`), `interception_hazards` (`monkeypatch`/`mock.patch` collisions), `marker_and_version_guards`, `indirect_couplings`, and `candidate_files_and_siblings` (`sibling_matrix` with `caller_role`, `raises`, `warns`, `kw_args`, `unconstrained_mock`)."
        )
    if fv_tools:
        lines.append(
            "- Use `fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call), and `fv.py z3-verify` only to confirm crisp scalar `Mode-A` conflicts (never use Z3 `NO_UPDATE` to exclude `Mode-B` tests)."
        )
    lines.append(
        "- **Step B — Draft Concise OpenSpec Artifacts & Apply `Mode-A / Mode-B` + Role Precision**: Skip `design.md` on `1B`/`1C`/single-module tasks. Never write 'add a new test in implementation' to dodge existing tests:\n"
        "  1. `Mode-A`: Select **ALL** conflicting assertions/`raises(match=...)`/signatures/changed-defaults, tests or `@parametrize` rows whose inputs trigger a newly added `Warning` without `pytest.warns`, `2-T1` & exact-case `exact_phrase_hits` edits (match exact target phrase/case without speculative expansion), and triggered `@xfail`/`monkeypatch`/unconstrained-`Mock`/`__dict__`/string-path couplings.\n"
        "  2. `Mode-B` (Dedicated Owner First, Parallel Group When Partitioned, `2-T1` Coverage Gaps): When one dedicated existing method already owns the changed validation/error/option contract, select **that dedicated owner** without dragging in unrelated positive rendering/feature siblings or out-of-scope interfaces. Select **multiple `Mode-B` methods** in a file/class when no single umbrella method exists and parallel methods symmetrically partition that contract (e.g. sync+async pairs or baseline functions all omitting an async branch). For `2-T1` test-coverage expansion tasks (unchanged production code), select the existing canonical tests covering the baseline/sync counterparts of the untested module branches — never return `[]` just because production behavior is unchanged!\n"
        "  3. `caller_role` Precision (`Q3b/Q3c`): Exclude `CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B` downstream callers keeping unchanged defaults (when triggering no new warning), narrow historical bug tests (`test_*_issue_123`), and interfaces outside the declared PR scope."
    )
    if spec_compiler:
        lines.append(
            "- **Step C — Standard Draft MRO Auto-Resolution & Immediate Finalize**: Write standard `contract.py` JSON (`{\"candidates\": [{\"path\": \"...\", \"symbols\": [\"...\"], \"reason\": \"...\"}]}`) to `/tmp/draft.json`, run:\n"
            "  `python3 /run/fv-tools/fv.py resolve-draft --repository /workspace --in-draft /tmp/draft.json --out-draft /tmp/resolved_draft.json`\n"
            "  (auto-resolves cross-file `Base*` inherited `ChildFile::ChildClass.test_*` -> `BaseFile::BaseClass.test_*` and verifies AST identities), then run:\n"
            "  `python3 /run/sdd-public/contract.py save --directory /workspace/openspec/changes < /tmp/resolved_draft.json`\n"
            "  `python3 /run/sdd-public/contract.py finalize --directory /workspace/openspec/changes --repository /workspace`\n"
            "  and **STOP immediately** once `finalize` succeeds!"
        )
    else:
        lines.append(
            "- Call `contract.py finalize` BEFORE summarizing and **STOP immediately** once `finalize` succeeds."
        )
    return "\n".join(lines)


OPENSPEC_V42_CONTEXT_CORE = OPENSPEC_V41_CONTEXT_CORE.replace(
    "(for literal wording/acronym fixes, match ONLY the exact target phrase/case rule without speculative expansion)",
    "(for editorial/typo/acronym PRs, word-bounded matches in test docstrings/comments/literals ARE valid in-scope targets alongside docs)",
).replace(
    "- **Dedicated Owner Sufficiency**: When an edge-case fix, validation error, or option is already owned by **one dedicated contract method** in the target file (e.g., an argument-validation / error-contract test or `@parametrize` table), select **that dedicated owner alone** — do NOT drag in positive rendering/feature siblings or interfaces outside the declared PR scope!",
    "- **Per-Symbol Dedicated Owner**: Select the dedicated `DIRECT_SYMBOL_OWNER` / `@parametrize` owner for **each** modified production symbol/method (when a single dedicated method in a file already owns that symbol's validation/error/option contract, do NOT drag in non-owner rendering/feature siblings or out-of-scope interfaces)!",
)


def render_openspec_v42_config_yaml(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    ctx = OPENSPEC_V42_CONTEXT_CORE.rstrip()
    tool_ctx = _v41_tool_context(
        fv_tools=fv_tools,
        spec_compiler=spec_compiler,
        repo_graph_on=repo_graph_on,
    )
    if tool_ctx:
        ctx += "\n\n" + tool_ctx
    doc = {
        "schema": "spec-driven",
        "context": ctx + "\n",
        "rules": {k: list(v) for k, v in OPENSPEC_V41_RULES.items()},
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 9200, f"v4.2 config.yaml exceeded 9,200 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v42_prompt_overlay(
    *,
    fv_tools: bool = True,
    spec_compiler: bool = True,
    repo_graph_on: bool = True,
) -> str:
    base = render_v41_prompt_overlay(
        fv_tools=fv_tools,
        spec_compiler=spec_compiler,
        repo_graph_on=repo_graph_on,
    )
    return (
        base.replace("OpenSpec-Routed v4.1", "OpenSpec-Routed v4.2")
        .replace(
            "match exact target phrase/case without speculative expansion",
            "word-bounded matches in test docstrings/comments/literals ARE valid in-scope targets alongside docs",
        )
        .replace(
            "When one dedicated existing method already owns the changed validation/error/option contract, select **that dedicated owner** without dragging in unrelated positive rendering/feature siblings or out-of-scope interfaces.",
            "Select the dedicated `DIRECT_SYMBOL_OWNER` / `@parametrize` owner for **each** modified production symbol/method; within a file, when one dedicated method already owns that symbol's validation/error/option contract, do not drag in non-owner rendering/feature siblings or out-of-scope interfaces, and never dump entire test files indiscriminately.",
        )
    )
