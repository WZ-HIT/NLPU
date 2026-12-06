"""OpenSpec-Routed v3 config.yaml and Detect-stage prompt overlay.

Derived strictly from the 157-PR Full-Train white-box reverse analysis, with ZERO
repository-specific literals (enforced by `tests/test_openspec_v3.py` across all 10 repos):
1. Replaces OpenSpec's greenfield "add new test in implementation" framing in `tasks.md`
   with a mandatory **Candidate Audit Ledger** over existing repository tests.
2. Replaces the `v2.4` Z3 `NO_UPDATE => exclude` fallacy with the **Mode-A / Mode-B / Mode-C**
   Update-Mode Decision Matrix grounded in Repo Implicit Constraints (`Q2a-Q2d`) and
   SE/Testing Common Sense (`Q3a-Q3d`).
3. Supports clean ablation via `implicit_probe=False` (`v3-Norm-Only`) vs `implicit_probe=True` (`v3-Full`).
"""
from __future__ import annotations

import yaml

OPENSPEC_V3_CONTEXT_CORE = """\
You are running OpenSpec in a non-interactive, read-only Detect stage. Your sole goal is to localize **existing repository test functions/methods** (`path::Class.method` or `path::function`) that will be modified for the PR in `/task-input/task.md`.

## Core Localization Shift (Read First)
- **Never offload testing onto hypothetical future functions**: Do NOT write "add a new test in implementation" in `tasks.md` to justify `candidates: []`. Maintainers routinely update/extend **existing** `@parametrize` tables, canonical owner tests, compliance base classes, `2-T1` test bodies, or `@xfail`/version guards in place!
- **Non-interactive**: Never ask questions; record unresolved ambiguities in `proposal.md` and clear all `contract.py` `pending` items before `contract.py finalize`.

## Step 1: Two-Stage Routing (Declare at Top of `proposal.md`)
1. **Stage-1 Completeness Route**:
   - `1A_FULL_PROSE` (7-10, D4=2): Full contract delta + implicit-constraint & update-mode audit; skip `design.md` unless multi-subsystem.
   - `1B_SHORT_ANCHORED` (5-6, D4=2): Read anchored base code & nearby tests first; concise `proposal.md` + `tasks.md` (`skip_specs: true` if structural).
   - `1C_INFO_MISSING` (0-4 or D4<2): Separate Verified Facts vs. Ambiguities, lock bounded `Declared Scope`, accept both Direct (`path:line`) and Indirect/Contextual (inheritance/fixture/parametrization/test-suite pattern) evidence inside scope, save early `contract.py save`, skip `design.md`. Do NOT default to `[]` when `2-T1` or concrete anchors identify existing tests.
2. **Stage-2 Evolution Route** (primary + optional secondary union):
   - `2-P1` Production Behavioral (bug fix, feature, validation/error message)
   - `2-P2` Production Structural / API (deprecation, rename, privatization, signature/inheritance)
   - `2-T1` Standalone Test Maintenance (flaky fix, dedup, test typing, mock/assertion refactor — search `tests/` directly without forcing a production detour!)
   - `2-T2` Adaptive Infra / Config / Version (Python/dependency version, CI/warnings)

## Step 2: Extract Repo Implicit Constraints (`Q2a-Q2d`) From Base Repository
- **`Q2a` Test Granularity & Idiom**: Check if target test files use `@parametrize` tables, single-entry files (`<=3` tests), cohesive `Test*` classes, or multi-assertion canonical owner methods (`test_<symbol>`).
- **`Q2b` Config Gates, Warnings & Marker Reversals**: Check `pyproject.toml`/`setup.cfg`/`pytest.ini`/`mypy.ini`/`conftest.py` (`filterwarnings=error`, `xfail_strict`, `mypy` overrides, `autouse` fixtures) and scan existing tests for `@xfail(reason=...)`, `@skip*`, or `version_info` guards matching the target/version!
- **`Q2c` Base-Class Compliance, Introspection & String Paths**: Check shared abstract `Base*`/`*Mixin` test classes, module `.__dict__`/`dir()` iteration (lazy imports), unconstrained `Mock()`, and string-literal dotted paths (`"pkg.mod..."`, privatization/renames).
- **`Q2d` Registries & Sibling Symmetry**: Check aggregate config/rcParam/settings tests and sibling method symmetry.

## Step 3: Three-Mode Update Decision Matrix (`Mode-A / Mode-B / Mode-C` & Common Sense `Q3a-Q3d`)
Classify every close candidate test in `tasks.md`:
- **`Mode-A` (Direct Conflict, `2-T1` Test Maintenance, or Gate Unblocking -> SELECT ALL MATCHING)**:
  (i) Assertion, `raises(..., match=...)` regex, return tuple/signature, or changed default directly conflicts; (ii) **`2-T1` standalone test maintenance** directly modifies, types, deduplicates, stabilizes, or refactors existing test methods in the scoped test file/class; or (iii) `filterwarnings=error`, obsolete `@xfail`/`@skip`/version guard (`Q2b`), string-literal path, or `.__dict__` coupling (`Q2c`) fires. **Select every matching method** across affected test classes/files.
- **`Mode-B` (Backward-Compatible In-Place Expansion -> SELECT COMPLETE CANONICAL HOME(S))**:
  Even when legacy inputs still pass (`Z3` frame = `NO_UPDATE`!), when `2-P1`/`2-P2`/`2-T2` fixes an edge case or adds a supported input/option/dtype/hook AND the suite covers that symbol/protocol via **`@parametrize` tables**, **canonical owner/aggregate methods** (`test_<symbol>`, config-dict tests), **inherited compliance `Base*` suites**, or **a cohesive `Test*` class / paired unit+CLI group**, maintainers extend those existing methods **in place**. Select **all** canonical/`@parametrize`/sibling methods exercising the affected contract dimension (do NOT cap at 1 method when multiple sibling methods in `Test<Target>` or unit+CLI suites share that contract!). **IRON RULE (`Q3a`)**: Z3 `NO_UPDATE` NEVER excludes `Mode-B` canonical tests!
- **`Mode-C` (True Standalone New Function -> Exclude Only Narrow Unrelated Callers)**:
  Exclude a nearby test ONLY when it is a narrow historical bug check (`test_<sym>_old_issue`) unrelated to the changed case or an incidental downstream caller testing an unrelated feature (`Q3b`). Before publishing `[]`, re-check the 2-5 closest existing tests against `Mode-A` (`2-T1` included) and `Mode-B`.

### Precision Guardrails (`Q3b-Q3d`)
- **`Q3b` Default Preservation vs. Shift**: Optional parameter preserving old default -> select canonical owner/`Test*` home (`Mode-B`), NOT unrelated downstream callers keeping defaults; changed default/deprecation -> select ALL affected callers (`Mode-A`).
- **`Q3c` Sibling Gap & Helper Boundary**: Select sibling methods covering the affected dimension; stop at shared helpers unless conflict args/assertions sit inline in `test_*`.
- **`Q3d` Positive-Negative Symmetry**: Check BOTH positive tests and negative `raises` tests when validation/errors change.
"""

OPENSPEC_V3_RULES: dict[str, list[str]] = {
    "proposal": [
        "Open `proposal.md` with `## Routing & Bounded Scope` (Stage-1 Route, Stage-2 Route, bounded target production/config/test files).",
        "Include `## Explicit Requirements vs. Repo Implicit Constraints` separating PR-stated facts from verified Base-repo implicit constraints (`Q2a` test granularity, `Q2b` config/warning/`@xfail`/version gates, `Q2c` base-class/reflection/string-path couplings, `Q2d` registry/sibling symmetry).",
        "Never ask user questions; record assumptions briefly and keep scope grounded in concrete repository symbols.",
    ],
    "specs": [
        "Write concise atomic contract clauses (`C1`, `C2`, ...) covering changed cases, preserved frame cases, exception/warning contracts, and marker/version-guard changes.",
        "Respect `skip_specs` when a change is purely structural test maintenance with no behavioral contract delta.",
    ],
    "design": [
        "Skip `openspec instructions design` and `design.md` by default (especially for `1B`, `1C`, or single-module tasks) to conserve rollout budget.",
    ],
    "tasks": [
        "Treat `tasks.md` strictly as a **Candidate Audit Ledger** over existing repository tests — NEVER write 'add a new standalone test in implementation' to dodge selecting `Mode-B` in-place candidates.",
        "For each close candidate `path::symbol`, record: Granularity (`PARAMETRIZED` | `CANONICAL_AGGREGATE` | `NARROW_ATOMIC`), Verdict (`SELECT Mode-A` | `SELECT Mode-B` | `EXCLUDE`), and concise `path:line` or inheritance/fixture/config evidence.",
        "Run `contract.py finalize` BEFORE your final summary and STOP immediately once `finalize` succeeds.",
    ],
}

V3_FV_NORM_CONTEXT = """
## Formal Verification Quick Rules (`/run/fv-tools/fv.py`)
- `ast-scope` (`--summarize-by-file`, `--only-unconstrained-mocks`) for exact test IDs & mock checks.
- `mypy-diff` **STRICTLY for typing/annotation/`mypy`/signature PRs only** (single batched `--paths`).
- `z3-verify` tests **Mode-A direct assertion conflict only** (`SAT(old) & UNSAT(new)`) and frame non-breakage; a Z3 `NO_UPDATE` verdict NEVER rules out **`Mode-B` in-place expansion** of `@parametrize` or canonical owner tests!
""".rstrip()

V3_IMPLICIT_PROBE_CONTEXT = """
- **`repo-constraints` Static Implicit Probe (Run Early!)**: Run `python3 /run/fv-tools/fv.py repo-constraints --repository /workspace --anchors "<comma-separated target symbols/modules/versions>" --paths "<candidate test files/globs>"` to deterministically extract `Q2a` `@parametrize`/aggregate owner methods, `Q2b` `filterwarnings`/`mypy`/`@xfail`/version-skip guards, and `Q2c` base-class, `.__dict__`, and string-path couplings!
""".rstrip()

V3_PROMPT_OVERLAY_BASE = """

OpenSpec-Routed v3 workflow instructions:
- Read `/task-input/task.md` completely (including any `Referenced Pre-PR Issues` and `Requirement Readiness Assessment`), and follow `openspec/config.yaml`.
- Draft concise OpenSpec artifacts (`proposal.md`, delta `specs/` when applicable, and `tasks.md` as the **Candidate Audit Ledger**; skip `design.md` unless multi-subsystem).
- Apply **Step 2 (`Q2a-Q2d` Repo Implicit Constraints)** and **Step 3 (`Mode-A / Mode-B / Mode-C` + `Q3a-Q3d` Common Sense)**:
  1. Never treat "existing assertions still pass (`Z3 NO_UPDATE`)" as sufficient to return `[]`! Under **`Mode-A`**, select all directly conflicting assertions, `2-T1` standalone test-maintenance targets (search `tests/` directly!), and `Q2b`/`Q2c` gate/coupling hits. Under **`Mode-B`**, if the target symbol/protocol is covered by `@parametrize` tables, single-entry test files, canonical owner tests (`test_<symbol>`), config-dict tests, shared compliance `Base*` methods, or a cohesive `Test*` class / paired unit+CLI group, select **all** canonical methods sharing that contract dimension (do not truncate multi-method target classes to 1 method).
  2. For capability parity, deprecations, privatization, lazy imports, or version/CI updates, explicitly scan for `@xfail`/`@skip` reasons, `version_info` guards (`Q2b`), string-literal module paths (`"pkg.mod..."`), and `.__dict__` introspection (`Q2c`).
  3. Apply `Q3b-Q3d` precision: exclude incidental downstream callers that merely invoke a symbol with unchanged defaults while testing an unrelated feature (`Q3b`); check `raises(..., match=...)` negative tests alongside positive tests (`Q3d`); and on `1C_INFO_MISSING`, accept both direct and indirect/contextual evidence inside your bounded scope rather than defaulting to `[]`.
- Budget & Finalize-First Rule: Skip `openspec instructions design`/`design.md` on single-module or `1B`/`1C` tasks. Call `contract.py finalize` BEFORE summarizing (or immediately upon any 25k/10k token reminder) and **STOP immediately** once `finalize` succeeds.
""".rstrip()

V3_PROMPT_FV_NORM = """
- Formal verification CLI (`/run/fv-tools/fv.py`, offline/read-only, `/tmp` only):
  - Use `fv.py ast-scope --repository /workspace --paths "<glob>" --summarize-by-file` (and `--only-unconstrained-mocks` when new attributes are read on mocks).
  - Use `fv.py mypy-diff` **STRICTLY on typing/annotation/`mypy`/signature PRs** (1 batched `--paths` call).
  - Use `fv.py z3-verify --repository /workspace --json-spec /tmp/fv_spec.json` ONLY to confirm `Mode-A` conflicts and prune incidental frame callers — NEVER use Z3 `NO_UPDATE` to drop a `Mode-B` `@parametrize` or canonical-owner test!
""".rstrip()

V3_PROMPT_IMPLICIT_PROBE = """
  - **Mandatory Implicit-Constraint Probe (`fv.py repo-constraints`)**: Before locking `proposal.md` or excluding candidates, run ONE targeted call:
    `python3 /run/fv-tools/fv.py repo-constraints --repository /workspace --anchors "<comma-separated target symbols, module names, or version numbers>" --paths "<comma-separated candidate test files or globs>"`
    Use its JSON output (`repo_gates`, `marker_and_version_guards`, `candidate_file_granularity`, `indirect_couplings`) directly to populate `## Explicit Requirements vs. Repo Implicit Constraints` and identify `Mode-A` marker/string/introspection hits plus `Mode-B` `@parametrize`/canonical-owner methods!
""".rstrip()


def render_openspec_v3_config_yaml(*, fv_tools: bool = True, implicit_probe: bool = True) -> str:
    ctx = OPENSPEC_V3_CONTEXT_CORE.rstrip()
    if fv_tools:
        ctx += "\n\n" + V3_FV_NORM_CONTEXT
        if implicit_probe:
            ctx += "\n" + V3_IMPLICIT_PROBE_CONTEXT
    elif implicit_probe:
        ctx += "\n\n## Static Implicit-Constraint Probe (`/run/fv-tools/fv.py`)\n" + V3_IMPLICIT_PROBE_CONTEXT
    doc = {
        "schema": "spec-driven",
        "context": ctx + "\n",
        "rules": {k: list(v) for k, v in OPENSPEC_V3_RULES.items()},
    }
    rendered = yaml.safe_dump(doc, sort_keys=False, allow_unicode=False, width=100)
    assert len(rendered.encode("utf-8")) <= 9200, f"v3 config.yaml exceeded 9,200 B: {len(rendered.encode('utf-8'))}"
    return rendered


def render_v3_prompt_overlay(*, fv_tools: bool = True, implicit_probe: bool = True) -> str:
    out = V3_PROMPT_OVERLAY_BASE
    if fv_tools:
        out += "\n" + V3_PROMPT_FV_NORM
        if implicit_probe:
            out += "\n" + V3_PROMPT_IMPLICIT_PROBE
    elif implicit_probe:
        out += "\n- Static implicit-constraint CLI (`/run/fv-tools/fv.py`, offline/read-only):\n" + V3_PROMPT_IMPLICIT_PROBE
    return out
