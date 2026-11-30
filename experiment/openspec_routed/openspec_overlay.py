"""Native OpenSpec 1.12.0 config.yaml overlay and Detect stage prompt overlay.

Implements the agreed OpenSpec-Routed v1 design without patching the OpenSpec CLI:
1. Overrides spec-driven greenfield-development bias for Detect-stage test localization.
2. Stage 1 (Requirement Completeness Routing): 1A Full Prose / 1B Short-Anchored / 1C Info-Missing.
3. Stage 2 (Task Evolution-Type Routing): 2-P1 Production Behavioral / 2-P2 Production Structural & API /
   2-T1 Standalone Test Maintenance / 2-T2 Adaptive Infra & Build (plus primary+secondary union for tangled PRs).
4. Soft, open Graded Evidence Check (T1-T5) accepting both direct and indirect/contextual evidence.
"""

from __future__ import annotations

import yaml

OPENSPEC_CONFIG_DOC: dict[str, object] = {
    "schema": "spec-driven",
    "context": """\
You are running OpenSpec in a non-interactive, read-only Detect stage whose goal is to localize existing repository tests that must be updated or inspected for the PR described in /task-input/task.md.

## Adaptation Overrides (for Test Localization)
- Unlike greenfield feature design, you SHOULD cite concrete internal modules, classes, functions, fixtures, config keys, and existing test file/symbol/line anchors when grounding scope and localization decisions.
- Internal refactorings, deprecations, standalone test-suite maintenance, and CI/build/dependency updates can all require existing test updates even when no user-facing feature specification changes.
- This session is non-interactive: never wait for or ask the user questions. Record any unresolved ambiguity in `proposal.md` (under `## Unresolved Ambiguities / Assumptions`), and ensure `contract.py` `pending` items are resolved before calling `contract.py finalize`.

## Two-Stage Adaptive Routing (Declare Both Routes at the Top of proposal.md)

### Stage 1: Requirement Completeness Route
Read the automated Readiness Assessment card in /task-input/task.md (and verify it against the base repository):
- **1A_FULL_PROSE (Full Contract Spec, score 7-10, D4=2)**: Clear requirements and bounded scope. Produce proposal.md, delta specs (when behavior/API changes), design.md (only when architectural/multi-component), and tasks.md. Guard against conservative empty-list misses when requirements clearly impact existing tests.
- **1B_SHORT_ANCHORED (Anchor-First Lightweight Spec, score 5-6, short title with concrete target anchor & bounded action, D4=2)**: First inspect the anchored base source code and its direct test callers (the base code acts as the concrete specification). Then write a concise proposal.md and tasks.md. Retain OpenSpec's native `skip_specs: true` when no externally observable behavior contract changes, and skip design.md unless cross-cutting.
- **1C_INFO_MISSING (Ambiguity-Aware Gated Spec, score 0-4 or D4<2)**: Explicitly separate Verified Facts vs. Missing/Ambiguous Scope in `proposal.md`. Declare a bounded `Declared Scope` whitelist (specific modules/test files/patterns) in proposal.md before searching tests, and avoid blind repository-wide sweeps. Save an early revisable checkpoint via `contract.py save` after your first high-confidence checks, and clear all `pending` entries before `contract.py finalize`.

### Stage 2: Task Evolution-Type Route (General Maintenance Taxonomy)
Classify the task by its primary maintenance/evolution driver (if a PR mixes drivers, declare both a primary and secondary route and take the union of their candidate checks):
- **2-P1 Production Behavioral Change** (bug fix, feature, performance): Start from the production behavior/API being changed, then inspect unit, parametrized, and integration tests whose assertions, defaults, or expected exceptions conflict with the new behavior. Guard against conservative empty-list misses.
- **2-P2 Production Structural / API Evolution** (refactor, deprecation, removal, privatization, signature migration): Start from the changed symbol/contract and its call graph, distinguishing tests that directly assert or couple to the changed contract from incidental transitive callers. Guard against broad grep over-selection.
- **2-T1 Standalone Test Suite Maintenance** (flaky test fix, test restructuring/deduplication, test coverage, test-framework migration, test typing): Search directly inside `tests/` (test names, skip/xfail/TODO comments, timing/mock/framework idioms) without forcing a production-code detour. Distinguish in-place test-method edits from move/rename/shared-fixture-only changes.
- **2-T2 Adaptive / Infra & Build Maintenance** (Python version, dependency, CI matrix, warning filter, packaging/config): Start from configuration, compatibility shims, and `conftest`/marker/warning rules, then inspect version-, platform-, `importorskip`-, or warning-sensitive test branches plus any linked production compatibility code.

## Graded Open Evidence Check (Before Finalizing Candidates)
Evaluate candidate tests using an open checklist rather than a rigid closed filter:
- **T1**: Test assertion, expected output, or expected exception directly conflicts with the requested behavioral change.
- **T2**: Test directly calls, imports, subclasses, or asserts against a deprecated, removed, renamed, or signature-changed symbol.
- **T3**: Test mocks, patches, or configures defaults/settings/warnings affected by the change.
- **T4**: Task explicitly requests modifying, fixing, typing, or migrating this test's body or assertions.
- **T5 (Open / Indirect)**: Other explainable test-impact dependencies verified in the repository (e.g., base-class/mixin inheritance, shared fixtures, parametrization tables, dynamic dispatch, monkeypatching, or implicit side effects).

Accept BOTH **Direct Evidence** (exact `path:line` link in the test) and **Indirect/Contextual Evidence** (an explicit cross-file, fixture, or inheritance reasoning chain grounded in base code). Exclude only completely unsubstantiated bulk selections (e.g., merely sharing a directory, matching a generic keyword, or lacking a typing annotation with no task link). Before publishing an empty candidate list, perform a light sanity check on the 2-5 most relevant tests.
""",
    "rules": {
        "proposal": [
            "Start proposal.md with a concise `## Routing Decision` section declaring: Stage-1 Route (1A_FULL_PROSE | 1B_SHORT_ANCHORED | 1C_INFO_MISSING), Stage-2 Route (primary and optional secondary from 2-P1 | 2-P2 | 2-T1 | 2-T2), and a bounded `Declared Scope` (target production/config/test files or patterns).",
            "For 1B_SHORT_ANCHORED, read the anchored base code first and summarize the verified current behavior before drafting scope.",
            "For 1C_INFO_MISSING, explicitly separate Verified Facts from Missing/Ambiguous Scope, and avoid speculative repository-wide sweeps.",
            "Cite concrete repository files, symbols, and existing test files where observed; do not stay abstract when exact anchors exist.",
            "Never ask the user questions; record unresolved ambiguities in `proposal.md` under `## Unresolved Ambiguities / Assumptions` (do not leave `contract.py` `pending` non-empty at finalize).",
        ],
        "specs": [
            "Focus delta scenarios on observable contracts, exceptions, defaults, deprecations, or compatibility constraints that determine which existing tests must be updated.",
            "If the change is purely internal test maintenance or non-behavioral refactoring with no contract change, respect OpenSpec's `skip_specs` mechanism rather than inventing synthetic requirements.",
        ],
        "design": [
            "Skip design.md for simple single-symbol or anchor-first lightweight changes (especially 1B_SHORT_ANCHORED or straightforward 2-T1 test fixes).",
            "When design.md is created, trace concrete code-to-test coupling (direct calls, base classes, fixtures, parametrization, settings/warnings) so candidate localization is verifiable.",
        ],
        "tasks": [
            "Organize tasks around concrete verification checks mapped to the declared Stage-2 route (production-to-test for 2-P1/2-P2, direct test-suite checks for 2-T1, config/compat-to-test checks for 2-T2).",
            "For every selected candidate test, record its evidence category (T1-T5) and whether the evidence is Direct (`path:line`) or Indirect/Contextual (inheritance/fixture/dispatch chain).",
            "Before finalizing an empty candidate list, include a brief sanity-check note covering the 2-5 closest tests inspected.",
        ],
    },
}

ROUTED_PROMPT_OVERLAY = """

OpenSpec-Routed v1 workflow instructions:
- Read /task-input/task.md completely, including any `Referenced Pre-PR Issues` and the `Requirement Readiness Assessment` card.
- Follow the project `openspec/config.yaml` context and artifact rules when running OpenSpec (`openspec instructions ...`).
- In `proposal.md`, open with `## Routing Decision` declaring both:
  1. **Stage-1 Completeness Route**: `1A_FULL_PROSE` (full spec), `1B_SHORT_ANCHORED` (inspect anchored base code first, lightweight spec), or `1C_INFO_MISSING` (separate verified facts vs. ambiguities, bounded `Declared Scope`, early revisable `contract.py save`).
  2. **Stage-2 Evolution-Type Route**: primary (and optional secondary for tangled PRs, taking candidate union) from `2-P1` (production behavioral), `2-P2` (production structural/API), `2-T1` (standalone test maintenance — search `tests/` directly), or `2-T2` (adaptive infra/build/config).
- Apply the open Graded Evidence Check (`T1`-`T5`): accept both direct (`path:line`) and indirect/contextual (fixture/inheritance/parametrization/dispatch) evidence; avoid only unsubstantiated bulk sweeps. Before finalizing an empty list, run a light sanity check on the 2-5 closest tests.
- Never ask interactive user questions; document genuine unresolved ambiguities in `proposal.md`, resolve all `contract.py` `pending` items before calling `contract.py finalize`, and publish through `contract.py` as required.
""".rstrip()


FV_TOOLS_CONTEXT_ADDENDUM = """

## Formal Verification Tools (/run/fv-tools/fv.py — Read-Only, Offline, Byte-Bounded)
You have an offline static & symbolic verification CLI at `python3 /run/fv-tools/fv.py` (uses `/run/fv-runtime` automatically; writes temp caches only to `/tmp`; never modifies `/workspace` or runs project tests). Use it **conditionally by Stage-2 route** rather than blindly on every PR:

1. **Structural / Typing / Config Maintenance (`2-T1`, `2-T2`, `2-P2`)**:
   - Run `python3 /run/fv-tools/fv.py ast-scope --repository /workspace ...` (supports `--from-pyproject-untyped`, `--modules`, `--paths`, `--only-untyped`, `--calls`, `--decorator`, `--name-regex`, `--offset N`) to enumerate exact `path::Class.method` test identities without broad regex guesswork.
   - For typing checks, `check_untyped_defs` flips, or API signature changes, run `python3 /run/fv-tools/fv.py mypy-diff --repository /workspace --flip-pyproject-untyped` (or `--paths ... --config-file /tmp/mypy.ini` / `--stub-dir /tmp/fv-stubs`).
   - Follow `pagination` (`--section direct|helper|non_test --offset N`) to inspect truncated pages without exceeding token budgets.
   - **Precision rule**: Prioritize `direct_test_errors` (in-body type/signature errors). For `helper_call_only_tests` (only `[no-untyped-call]`), first inspect whether typing or updating the shared helper/fixture resolves them before selecting all caller tests. Never submit all untyped tests in a module without checking `mypy-diff` errors.

2. **Production Behavioral Changes (`2-P1`, especially `1A_FULL_PROSE` and before submitting an empty list)**:
   - When the task specifies crisp input/output rules, formatting, defaults, ranges, or precedence, you MAY write a compact 30-50 line Z3 spec at `/tmp/fv_spec.py` (defining `build_spec(z3)` with `prefix_diff_check` and candidate test checks) and run:
     `python3 /run/fv-tools/fv.py z3-verify --repository /workspace --spec /tmp/fv_spec.py --timeout 10`
   - The tool enforces a mandatory **Pre-Fix Discrimination Gate** (`old_spec != new_spec` must be SAT) and returns `{MUST_UPDATE, NO_UPDATE, UNCERTAIN}` with concrete counterexamples.
   - **Anti-conservative-empty-list rule**: In `1A_FULL_PROSE` / `2-P1`, do NOT conclude `{"candidates": []}` purely from informal prose reasoning before inspecting shared helpers/base classes/subclasses and (when applicable) checking whether the 2-6 closest existing test assertions conflict with the new behavior.
   - **Graceful fallback**: If the behavior involves async reactor timing, network I/O, or dynamic runtime state unsuitable for SMT, skip Z3 or mark `UNCERTAIN` and verify directly in base source code.

3. **Evidence Recording**:
   - When a `decisions.py` record uses `fv.py` output, prefix the `support` or `against` entry with `[FV:MYPY]`, `[FV:AST]`, or `[FV:Z3:UNSAT]` plus the concrete `file:line` or witness (keep `contract.py` final schema unchanged).
""".rstrip()

FV_TOOLS_PROMPT_ADDENDUM = """
- Formal verification CLI (`python3 /run/fv-tools/fv.py`, read-only/offline) is mounted for conditional verification:
  - For `2-T1`/`2-T2`/`2-P2` typing, config, or signature maintenance, use `fv.py ast-scope` and `fv.py mypy-diff` (paging via `--section direct|helper --offset N`) instead of blind sweeps; inspect `direct_test_errors` first and verify whether shared-helper fixes cover `helper_call_only_tests`.
  - For `2-P1` crisp behavioral changes (especially `1A_FULL_PROSE` or before returning an empty list), you may write `/tmp/fv_spec.py` and run `fv.py z3-verify --repository /workspace --spec /tmp/fv_spec.py` to test candidate assertions for concrete counterexamples; gracefully skip/fallback to source inspection for async/IO/unmodelable behavior.
""".rstrip()


def render_openspec_config_yaml(*, fv_tools: bool = False) -> str:
    """Render deterministic YAML compatible with OpenSpec 1.12.0 config loader."""
    if not fv_tools:
        return yaml.safe_dump(OPENSPEC_CONFIG_DOC, sort_keys=False, allow_unicode=False, width=100)
    doc = {
        "schema": OPENSPEC_CONFIG_DOC["schema"],
        "context": str(OPENSPEC_CONFIG_DOC["context"]).rstrip() + "\n" + FV_TOOLS_CONTEXT_ADDENDUM + "\n",
        "rules": {
            key: list(vals)
            for key, vals in dict(OPENSPEC_CONFIG_DOC["rules"]).items()  # type: ignore[arg-type]
        },
    }
    doc["rules"]["tasks"].append(
        "When Stage-2 involves typing/config/signature checks (2-T1/2-T2/2-P2) or crisp behavioral rules (2-P1), use `/run/fv-tools/fv.py` (`ast-scope`, `mypy-diff`, or `z3-verify`) where applicable and cite `[FV:*]` witnesses alongside T1-T5 evidence."
    )
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)


def render_routed_prompt_overlay(*, fv_tools: bool = False) -> str:
    """Return the Detect-stage prompt addendum for OpenSpec-Routed v1 / v2-fv."""
    if not fv_tools:
        return ROUTED_PROMPT_OVERLAY
    return ROUTED_PROMPT_OVERLAY + "\n" + FV_TOOLS_PROMPT_ADDENDUM
