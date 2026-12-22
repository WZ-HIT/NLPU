"""v5.3 2x2 Factorial Prompt Builder & Symmetry Auditor (`F0 / F0+ / F1 / F1+` + Phase 4.5 `E / E+`).

Enforces Problem 1 & Problem 2 experimental controls:
1. Strict Within-Stage Symmetry (`F0` vs `F0+`, and `F1` vs `F1+`):
   - Identical max 3 search-modeling iterations (`MAX_SEARCH_ITERATIONS = 3`).
   - Identical 4-source contract DSL (`NL_EXPLICIT / REPO_IMPLICIT / COMMON_SENSE / UNKNOWN_AMBIGUOUS`).
   - Identical restricted test semantic model & intra-test call-origin dataflow (`/run/v53-spec/v53_tool.py`).
   - Identical 6-state obligation matrix (`/scratch/obligation_matrix.json`), 2D `Impact v Extension`
     decision table, symmetric null-hypothesis guard, and conservative `UNKNOWN` rules.
   - Zero host-label language (protects candidates backed by verifiable direct conflict evidence;
     never mentions "TP" or hidden labels).
   - Sole experimental difference: `F0+` and `F1+` mount `/run/v53-verify/v53_verify.py` to populate
     obligation impact/witness verdicts mechanically instead of agent-only model inspection.
2. Dual Budget Regimes + Zero-Waste Stage-2 Physical Deduplication:
   - `equal_370k` (Main): `F0@370k/3600s`, `F0+@370k/3600s`, `F1@120k/900s`, `F1+@120k/900s`.
   - `deployed_250k` (Deployed & `RQ1` equal-budget): `F0@250k/2700s`, `F0+@250k/2700s`, while `F1` and
     `F1+` remain byte-identical `120k/900s` so physical execution keys deduplicate across regimes.
3. 197-Task Stage-1 Independence (Problem 5.5 Fix):
   - Prepares `F0` and `F0+` on ALL 197 training tasks even when historical `Native P0` was unsealed
     (e.g. GLM `pandas-dev__pandas__pr70593`), flagging `prerequisite_p0_sealed=False` on `F1 / F1+` only.
4. Phase 4.5 Two-Stage Timing Ablation (`two_stage_timing`: `E` and `E+`):
   - Wraps sealed `F0@250k` and `F0+@250k` drafts in the exact free-review `R` prompt (`120k/900s`,
     zero formal tools) to pair directly against `L (= F1)` and `L+ (= F1+)`.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import random
from typing import Any

from .model_profiles import resolve_model_profile
from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import ALLOWED_TRAIN_DATASETS, render_stage2_rls_prompt

V53_FACTORIAL_PLAN_SCHEMA = "v53-factorial-plan-v1"
V53_PROMPT_TEMPLATE_VERSION = "v53-symmetric-2x2-prompt-v1"

FACTORIAL_ARMS: tuple[str, ...] = ("F0", "F0_plus", "F1", "F1_plus")
TIMING_ABLATION_ARMS: tuple[str, ...] = ("E", "E_plus")
SUPPORTED_BUDGET_REGIMES: tuple[str, ...] = ("equal_370k", "deployed_250k")

ARM_CONFIG_BY_REGIME: dict[str, dict[str, dict[str, Any]]] = {
    "equal_370k": {
        "F0": {
            "stage": "stage1",
            "verify_enabled": False,
            "mount_mode": "spec_only",
            "rollout_limit_tokens": 370_000,
            "reminder_tokens": [25_000, 10_000],
            "timeout_seconds": 3_600,
        },
        "F0_plus": {
            "stage": "stage1",
            "verify_enabled": True,
            "mount_mode": "spec_and_verify",
            "rollout_limit_tokens": 370_000,
            "reminder_tokens": [25_000, 10_000],
            "timeout_seconds": 3_600,
        },
        "F1": {
            "stage": "stage2",
            "verify_enabled": False,
            "mount_mode": "spec_only",
            "rollout_limit_tokens": 120_000,
            "reminder_tokens": [20_000, 8_000],
            "timeout_seconds": 900,
        },
        "F1_plus": {
            "stage": "stage2",
            "verify_enabled": True,
            "mount_mode": "spec_and_verify",
            "rollout_limit_tokens": 120_000,
            "reminder_tokens": [20_000, 8_000],
            "timeout_seconds": 900,
        },
    },
    "deployed_250k": {
        "F0": {
            "stage": "stage1",
            "verify_enabled": False,
            "mount_mode": "spec_only",
            "rollout_limit_tokens": 250_000,
            "reminder_tokens": [25_000, 10_000],
            "timeout_seconds": 2_700,
        },
        "F0_plus": {
            "stage": "stage1",
            "verify_enabled": True,
            "mount_mode": "spec_and_verify",
            "rollout_limit_tokens": 250_000,
            "reminder_tokens": [25_000, 10_000],
            "timeout_seconds": 2_700,
        },
        "F1": {
            "stage": "stage2",
            "verify_enabled": False,
            "mount_mode": "spec_only",
            "rollout_limit_tokens": 120_000,
            "reminder_tokens": [20_000, 8_000],
            "timeout_seconds": 900,
        },
        "F1_plus": {
            "stage": "stage2",
            "verify_enabled": True,
            "mount_mode": "spec_and_verify",
            "rollout_limit_tokens": 120_000,
            "reminder_tokens": [20_000, 8_000],
            "timeout_seconds": 900,
        },
    },
}

_FORBIDDEN_HOST_TERMS: tuple[str, ...] = (
    "true positive",
    "false positive",
    "false negative",
    "gold_testcases",
    "host-ten-repo-labels",
    "命中 tp",
    "真实 tp",
)

_SHARED_CONTRACT_AND_DECISION_PROTOCOL = """## Shared Formal Specification, Obligation Matrix & 2D Decision Protocol

You have read-only access to the base repository at `/workspace` (also `/task-input/task.md`), writable scratch space at `/scratch`, and the formal specification & test-modeling CLI at `/run/v53-spec/v53_tool.py`. Project runtime packages and test runners are intentionally disabled; do NOT run tests or modify `/workspace`.

### Step 1 — Four-Source Atomic Contract Extraction (`validate-contract`)
1. Inspect `/task-input/task.md` and 1–4 relevant production files in `/workspace` to understand existing signatures, defaults, exceptions, and warnings.
2. Write `/scratch/contract.json` decomposing the task into atomic clauses (`C1`, `C2`, ...) and validate it via:
   `python3 /run/v53-spec/v53_tool.py validate-contract --contract /scratch/contract.json --repository /workspace --out /scratch/validated_contract.json`
3. Every clause MUST record:
   - `source_kind`: `"NL_EXPLICIT"` | `"REPO_IMPLICIT"` | `"COMMON_SENSE"` | `"UNKNOWN_AMBIGUOUS"` (if the public task permits multiple valid implementations without specifying an interface change, classify as `"UNKNOWN_AMBIGUOUS"` rather than guessing an accidental implementation detail);
   - `provenance`: `{"task_quote": "...", "workspace_file": "rel/path.py", "start_line": 10, "end_line": 25}`;
   - `target_anchor`: `{"symbol": "target_fn", "file_path": "rel/path.py"}`;
   - `scope_predicate`: `{"default_change_state": "CHANGED"|"PRESERVED"|"NEW_OPTIONAL"|"UNKNOWN", "param_bindings": [{"param": "x", "mode": "any"|"omitted"|"explicit_eq"|"explicit_in", "value": ...}]}`;
   - `old_behavior`, `new_behavior`, and optional `bad_behaviors` using supported P0/P1 predicates (`str_eq`, `str_ne`, `str_contains`, `str_not_contains`, `str_startswith`, `str_endswith`, `str_not_endswith`, `int_cmp`, `bool_eq`, `none_check`, `enum_in`, `len_cmp`, `count_cmp`, `raises`, `no_exception`, `warns`, `no_warning`, `xfail_flip`, `all_of`, `any_of`, `not_pred`, or `{"kind": "unmodeled"}` when outside P0/P1).
4. Initialize the obligation coverage matrix (`MAX_SEARCH_ITERATIONS = 3`):
   `python3 /run/v53-spec/v53_tool.py init-obligations --contract /scratch/validated_contract.json --repository /workspace <<INIT_P0_ARG>>--out /scratch/obligation_matrix.json`

### Step 2 — Iterative Obligation-Driven Search & Test Semantic Modeling (At Most 3 Iterations)
Across **at most 3 search-modeling iterations**, discover/inspect candidate existing test methods in `/workspace` and build their restricted semantic models (parameter tables, call-origin dataflow, 1-hop helpers, warning gates, and `extension_role_hint`):
`python3 /run/v53-spec/v53_tool.py model-tests --repository /workspace --tests "path/test_a.py::test_x,..." --contract /scratch/validated_contract.json --out /scratch/test_models.json`

<<STEP2B_VERIFICATION_BLOCK>>

Whenever a non-ambiguous clause remains `UNCOVERED` or `OUT_OF_SCOPE` and iterations remain (`iteration < 3`), check the 5-way expansion checklist before marking `NEW_TEST_LIKELY`:
(1) sibling/integration/CLI test files; (2) shared test helpers calling the target; (3) inherited `def test_*` on cross-file `Base*` classes; (4) existing `@parametrize` tables owning in-place extension; (5) net-new feature requiring a newly authored test (`NEW_TEST_LIKELY`).
Assign each clause one of the 6 terminal obligation states: `DIRECT_EDIT`, `IN_PLACE_EXTENSION`, `SHARED_EDIT_ONLY`, `NEW_TEST_LIKELY`, `OUT_OF_SCOPE`, or `UNRESOLVED`.

### Step 3 — Unified 2D `Impact(t, C) v Extension(t, C)` Decision & Conservative `UNKNOWN` Rules
Evaluate every candidate existing source `def test_*` (count each `@parametrize` method once; exclude helpers, fixtures, and newly added tests) along TWO dimensions:
- **`Impact(t, C)`**: Does the requested change conflict with `t`'s existing assertion/gate (`CONFLICT`), leave `t`'s in-scope assertion unable to reject faulty behavior (`IN_SCOPE_WEAK_ASSERTION`), preserve all existing inputs of `t` (`EXISTING_INPUTS_PRESERVED`), or remain `UNKNOWN`?
- **`Extension(t, C)`**: Is `t` the dedicated `@parametrize` case table or canonical unit test responsible for in-place coverage extension of `C` (`CLEAR_OWNER`), an unrelated/default-only downstream caller (`CLEAR_NON_OWNER`), or `UNKNOWN`?

Apply this exact decision table:
1. `Impact = CONFLICT` (any `Extension`): **High-priority localize / protect candidate with verifiable direct conflict evidence**.
2. `Impact = IN_SCOPE_WEAK_ASSERTION`: **Select / retain when `t` is the canonical owner or weak check requiring strengthening**.
3. `Impact = EXISTING_INPUTS_PRESERVED` and `Extension = CLEAR_OWNER`: **Retain / select for in-place case or parameter-table extension** (existing rows passing NEVER justifies excluding a parameter-table owner!).
4. `Impact = EXISTING_INPUTS_PRESERVED` and `Extension = CLEAR_NON_OWNER` (with all other clauses & maintenance motives excluded): **Exclude / supports removal counterevidence**.
5. `Impact = EXISTING_INPUTS_PRESERVED` and `Extension = UNKNOWN`, or `Impact = UNKNOWN`: **Conservative handling — do NOT fabricate speculative additions on net-new/ambiguous tasks, and do NOT auto-remove initial candidates without concrete counterevidence**.
"""

_STEP2B_SPEC_ONLY = """#### Step 2.B — Semantic Alignment & Obligation Matrix Update (Contract + Test Model)
Compare `/scratch/validated_contract.json` against `/scratch/test_models.json` (`execution_instances`, `verified_origin`, `bound_args`, `extension_role_hint`, and `uncertainty_flags`). Record your cell alignments and clause terminal states in `/scratch/updates.json` and update the matrix:
`python3 /run/v53-spec/v53_tool.py update-obligations --matrix /scratch/obligation_matrix.json --updates /scratch/updates.json --advance-iteration`"""

_STEP2B_MACHINE_VERIFY = """#### Step 2.B — Machine Formal Verification & Obligation Matrix Update (`v53_verify.py`)
Run the 4-module machine verifier (`check_scope`, 4-step non-vacuous `check_conflict`, `check_weak_assertion` counterexample generator, and 2D `check_caller_preserved`) to populate `/scratch/obligation_matrix.json`:
`python3 /run/v53-verify/v53_verify.py check --repository /workspace --contract /scratch/validated_contract.json --models /scratch/test_models.json --matrix /scratch/obligation_matrix.json --out /scratch/verification_report.json`
Then record updated clause terminal states (`DIRECT_EDIT`, `IN_PLACE_EXTENSION`, `SHARED_EDIT_ONLY`, `NEW_TEST_LIKELY`, `OUT_OF_SCOPE`, `UNRESOLVED`) via:
`python3 /run/v53-spec/v53_tool.py update-obligations --matrix /scratch/obligation_matrix.json --updates /scratch/updates.json --advance-iteration`"""


def render_v53_arm_prompt(
    *,
    arm: str,
    task_markdown: str,
    canonical_p0: list[str] | None = None,
) -> str:
    """Render strictly symmetric prompt for `F0`, `F0_plus`, `F1`, or `F1_plus`."""
    if arm not in FACTORIAL_ARMS:
        raise ValueError(f"Unsupported v5.3 factorial arm: {arm!r}")

    is_stage2 = arm in {"F1", "F1_plus"}
    has_verify = arm in {"F0_plus", "F1_plus"}
    step2b = _STEP2B_MACHINE_VERIFY if has_verify else _STEP2B_SPEC_ONLY

    if not is_stage2:
        header = (
            "# Stage-1 Formal-Guided Existing Test Update Localization\n\n"
            "Identify existing source test functions or methods in `/workspace` whose contents must be "
            "updated for the software engineering task below.\n\n"
            "## Public Task Description\n\n"
            f"{task_markdown.strip()}\n\n"
        )
        protocol = (
            _SHARED_CONTRACT_AND_DECISION_PROTOCOL
            .replace("<<INIT_P0_ARG>>", "")
            .replace("<<STEP2B_VERIFICATION_BLOCK>>", step2b)
        )
        footer = (
            "\n## Final Normalization & Strict Output Contract\n\n"
            "1. Before emitting your final answer, canonicalize candidate paths and inherited MRO methods via:\n"
            "   `python3 /run/v53-spec/v53_tool.py resolve-output --repository /workspace --mode full --input-json /scratch/draft.json --out /scratch/resolved_output.json`\n"
            "2. Return `{\"testcases\": []}` when no existing test function/method requires modification (e.g., net-new feature covered by new tests or pure internal refactoring).\n"
            "3. Output ONLY a single JSON object as your final message in this exact schema:\n"
            "```json\n"
            "{\n"
            '  "testcases": ["relative/test_file.py::TestClass.test_method"]\n'
            "}\n"
            "```\n"
        )
        return f"{header}{protocol}{footer}"

    p0_list = list(canonical_p0 or [])
    p0_block = "\n".join(f"- `{cid}`" for cid in p0_list) if p0_list else "- *(empty list `[]`)*"
    header = (
        "# Stage-2 Formal-Guided Test Update Verification Review\n\n"
        "You are reviewing an initial method-level test localization draft (`P0`, saved at `/task-input/p0.json`) "
        "for the software engineering task below.\n"
        "**Symmetric Null Hypothesis**: Being reviewed does NOT imply `P0` missed tests or contains errors; "
        "when evidence is insufficient or `P0` (including `[]`) already holds, return empty `add` and `remove` lists.\n\n"
        "## Public Task Description\n\n"
        f"{task_markdown.strip()}\n\n"
        "## Initial Sealed Draft (`P0`)\n\n"
        f"{p0_block}\n\n"
    )
    protocol = (
        _SHARED_CONTRACT_AND_DECISION_PROTOCOL
        .replace("<<INIT_P0_ARG>>", "--p0-json /task-input/p0.json ")
        .replace("<<STEP2B_VERIFICATION_BLOCK>>", step2b)
    )
    footer = (
        "\n## Final Delta Normalization & Strict Output Contract\n\n"
        "1. Model all methods in `P0` plus any additional candidates discovered when checking uncovered clauses in `/workspace`.\n"
        "2. Before emitting your final answer, canonicalize `add` and `remove` against `P0` via:\n"
        "   `python3 /run/v53-spec/v53_tool.py resolve-output --repository /workspace --mode delta --p0-json /task-input/p0.json --input-json /scratch/delta_draft.json --out /scratch/resolved_output.json`\n"
        "3. Output ONLY a single JSON object as your final message in this exact schema:\n"
        "```json\n"
        "{\n"
        '  "add": ["relative/test_file.py::TestClass.test_omitted"],\n'
        '  "remove": ["relative/test_file.py::test_existing_in_p0"],\n'
        '  "notes": "Brief clause & obligation justification for each add/remove decision."\n'
        "}\n"
        "```\n"
    )
    return f"{header}{protocol}{footer}"


def audit_four_arm_prompt_symmetry(prompts_by_arm: dict[str, str]) -> dict[str, Any]:
    """Verify mathematically that `(F0, F0+)` and `(F1, F1+)` differ ONLY in `_STEP2B` block and contain zero host terms."""
    errors: list[str] = []
    for arm in FACTORIAL_ARMS:
        if arm not in prompts_by_arm:
            errors.append(f"missing_arm_prompt:{arm}")
            continue
        low = prompts_by_arm[arm].lower()
        for bad in _FORBIDDEN_HOST_TERMS:
            if bad in low:
                errors.append(f"{arm}:contains_forbidden_host_term:{bad}")
        if "at most 3 search-modeling iterations" not in low:
            errors.append(f"{arm}:missing_unified_3_iteration_rule")
        if "impact(t, c)" not in low or "extension(t, c)" not in low:
            errors.append(f"{arm}:missing_2d_impact_extension_protocol")

    if "F0" in prompts_by_arm and "F0_plus" in prompts_by_arm:
        f0_norm = prompts_by_arm["F0"].replace(_STEP2B_SPEC_ONLY, "<STEP2B>")
        f0p_norm = prompts_by_arm["F0_plus"].replace(_STEP2B_MACHINE_VERIFY, "<STEP2B>")
        if f0_norm != f0p_norm:
            errors.append("stage1_asymmetry:F0_and_F0_plus_differ_outside_Step2B")
        if "/run/v53-verify" in prompts_by_arm["F0"]:
            errors.append("F0_mentions_v53_verify_path")

    if "F1" in prompts_by_arm and "F1_plus" in prompts_by_arm:
        f1_norm = prompts_by_arm["F1"].replace(_STEP2B_SPEC_ONLY, "<STEP2B>")
        f1p_norm = prompts_by_arm["F1_plus"].replace(_STEP2B_MACHINE_VERIFY, "<STEP2B>")
        if f1_norm != f1p_norm:
            errors.append("stage2_asymmetry:F1_and_F1_plus_differ_outside_Step2B")
        if "/run/v53-verify" in prompts_by_arm["F1"]:
            errors.append("F1_mentions_v53_verify_path")

    return {"ok": len(errors) == 0, "errors": errors}


def compute_physical_execution_key(
    *,
    model_profile: str,
    task_id: str,
    base_sha: str,
    task_md_sha256: str,
    prompt_sha256: str,
    p0_sha256: str | None,
    mount_mode: str,
    rollout_limit_tokens: int,
    timeout_seconds: int,
) -> str:
    """Content-addressed physical execution key (deduplicates `F1 / F1+` across `equal_370k` and `deployed_250k`)."""
    payload = json.dumps(
        {
            "model_profile": model_profile,
            "task_id": task_id,
            "base_sha": base_sha,
            "task_md_sha256": task_md_sha256,
            "prompt_sha256": prompt_sha256,
            "p0_sha256": p0_sha256,
            "mount_mode": mount_mode,
            "rollout_limit_tokens": rollout_limit_tokens,
            "timeout_seconds": timeout_seconds,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "phys_" + hashlib.sha256(payload).hexdigest()[:24]


def prepare_v53_factorial_materials(
    *,
    stage1_model_root: Path,
    output_dir: Path,
    task_ids: list[str],
    model_profile: str = "deepseek-flash",
    budget_regime: str = "equal_370k",
    seed: str = "v53-factorial-arm-order-20261222",
) -> dict[str, Any]:
    """Prepare 4-arm (`F0, F0+, F1, F1+`) prompts & plan manifest (`0` live model calls).

    Supports ALL 197 tasks for `F0 / F0+` even when `Native P0` was unsealed in Stage 1.
    """
    if budget_regime not in SUPPORTED_BUDGET_REGIMES:
        raise ValueError(f"Unsupported budget_regime: {budget_regime!r} (expected {SUPPORTED_BUDGET_REGIMES})")
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("Duplicate task IDs in task_ids")

    spec = resolve_model_profile(model_profile)
    seals_f = stage1_model_root / "native-train-seals.jsonl"
    if not seals_f.is_file():
        raise FileNotFoundError(f"Missing Stage-1 seals file: {seals_f}")

    seals_by_tid = {
        str(r["task_id"]): r
        for r in (json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    targets_by_tid: dict[str, dict[str, Any]] = {}
    for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
        pf = stage1_model_root / sub / "plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                targets_by_tid[str(tgt["task_id"])] = tgt

    output_dir.mkdir(parents=True, exist_ok=True)
    regime_cfg = ARM_CONFIG_BY_REGIME[budget_regime]
    items: list[dict[str, Any]] = []
    symmetry_failures = 0

    for tid in sorted(task_ids):
        if tid not in seals_by_tid or tid not in targets_by_tid:
            raise KeyError(f"Task {tid!r} missing from Stage-1 seals or plans under {stage1_model_root}")
        srec = seals_by_tid[tid]
        tgt = targets_by_tid[tid]
        dset = str(srec.get("dataset") or "")
        if dset not in ALLOWED_TRAIN_DATASETS:
            raise ValueError(f"Task {tid!r} has unsupported dataset {dset!r}")

        tdir = Path(tgt["task_dir"])
        task_md_path = tdir / "experiment-inputs/task.md"
        task_md = task_md_path.read_text(encoding="utf-8")
        task_md_sha = sha256_file(task_md_path)
        base_sha = str(tgt.get("base_sha") or "")

        p0_sealed = bool(srec.get("sealed") is True)
        canonical_p0 = list(srec.get("canonical_p0") or []) if p0_sealed else []
        p0_sha = (
            hashlib.sha256(json.dumps(canonical_p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            if p0_sealed
            else None
        )

        prompts_by_arm: dict[str, str] = {}
        prompt_sha_by_arm: dict[str, str] = {}
        phys_key_by_arm: dict[str, str | None] = {}

        for arm in FACTORIAL_ARMS:
            acfg = regime_cfg[arm]
            ptxt = render_v53_arm_prompt(
                arm=arm,
                task_markdown=task_md,
                canonical_p0=canonical_p0 if acfg["stage"] == "stage2" else None,
            )
            prompts_by_arm[arm] = ptxt
            p_file = output_dir / f"arm_{arm}" / "tasks" / tid / "prompt.txt"
            p_file.parent.mkdir(parents=True, exist_ok=True)
            p_file.write_text(ptxt, encoding="utf-8")
            psha = sha256_file(p_file)
            prompt_sha_by_arm[arm] = psha

            if acfg["stage"] == "stage2" and not p0_sealed:
                phys_key_by_arm[arm] = None
            else:
                phys_key_by_arm[arm] = compute_physical_execution_key(
                    model_profile=spec.profile_name,
                    task_id=tid,
                    base_sha=base_sha,
                    task_md_sha256=task_md_sha,
                    prompt_sha256=psha,
                    p0_sha256=p0_sha if acfg["stage"] == "stage2" else None,
                    mount_mode=acfg["mount_mode"],
                    rollout_limit_tokens=int(acfg["rollout_limit_tokens"]),
                    timeout_seconds=int(acfg["timeout_seconds"]),
                )

        sym_audit = audit_four_arm_prompt_symmetry(prompts_by_arm)
        if not sym_audit["ok"]:
            symmetry_failures += 1
            raise RuntimeError(f"Four-arm prompt symmetry violation on {tid}: {sym_audit['errors']}")

        rng = random.Random(f"{seed}|{spec.profile_name}|{budget_regime}|{tid}")
        exec_order = list(FACTORIAL_ARMS)
        rng.shuffle(exec_order)

        items.append({
            "task_id": tid,
            "dataset": dset,
            "base_sha": base_sha,
            "stage1_task_dir": str(tdir),
            "task_md_sha256": task_md_sha,
            "prerequisite_p0_sealed": p0_sealed,
            "canonical_p0": canonical_p0,
            "p0_sha256": p0_sha,
            "arm_execution_order": exec_order,
            "prompt_sha256_by_arm": prompt_sha_by_arm,
            "physical_key_by_arm": phys_key_by_arm,
            "symmetry_audit_passed": True,
        })

    plan_doc = {
        "schema": V53_FACTORIAL_PLAN_SCHEMA,
        "prompt_template_version": V53_PROMPT_TEMPLATE_VERSION,
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "model_profile": spec.profile_name,
        "budget_regime": budget_regime,
        "arms": list(FACTORIAL_ARMS),
        "arm_configs": regime_cfg,
        "seed": seed,
        "task_count": len(items),
        "symmetry_failures": symmetry_failures,
        "items": items,
    }
    write_json(output_dir / "factorial-plan.json", plan_doc)
    return plan_doc


def prepare_phase45_timing_ablation_materials(
    *,
    stage1_model_root: Path,
    f0_250k_runs_jsonl: Path,
    output_dir: Path,
    task_ids: list[str],
    model_profile: str = "deepseek-flash",
    seed: str = "v53-phase45-timing-20261222",
) -> dict[str, Any]:
    """Prepare Phase 4.5 two-stage timing ablation (`E` from `F0@250k`, `E_plus` from `F0+@250k`) using bare `R` free review."""
    spec = resolve_model_profile(model_profile)
    targets_by_tid: dict[str, dict[str, Any]] = {}
    for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
        pf = stage1_model_root / sub / "plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                targets_by_tid[str(tgt["task_id"])] = tgt

    f0_rows = {
        str(r["task_id"]): r
        for r in (json.loads(ln) for ln in f0_250k_runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    arm_cfgs = {
        arm: {
            "stage": "stage2",
            "verify_enabled": False,
            "mount_mode": "bare_free_review",
            "source_stage1_arm": "F0" if arm == "E" else "F0_plus",
            "rollout_limit_tokens": 120_000,
            "reminder_tokens": [20_000, 8_000],
            "timeout_seconds": 900,
        }
        for arm in TIMING_ABLATION_ARMS
    }

    items: list[dict[str, Any]] = []
    for tid in sorted(task_ids):
        row = f0_rows[tid]
        tgt = targets_by_tid[tid]
        tdir = Path(tgt["task_dir"])
        task_md_path = tdir / "experiment-inputs/task.md"
        task_md = task_md_path.read_text(encoding="utf-8")
        task_md_sha = sha256_file(task_md_path)
        base_sha = str(tgt.get("base_sha") or "")

        p0_by_arm: dict[str, list[str]] = {}
        p0_sealed_by_arm: dict[str, bool] = {}
        p0_sha_by_arm: dict[str, str | None] = {}
        prompt_sha_by_arm: dict[str, str] = {}
        phys_key_by_arm: dict[str, str | None] = {}

        for arm, acfg in arm_cfgs.items():
            src_res = (row.get("arms") or {}).get(acfg["source_stage1_arm"]) or {}
            s1_ok = bool(src_res.get("sealed") is True and not src_res.get("has_failure"))
            s1_pred = list(src_res.get("final_pred") or []) if s1_ok else []
            p0_by_arm[arm] = s1_pred
            p0_sealed_by_arm[arm] = s1_ok
            p0_sha = (
                hashlib.sha256(json.dumps(s1_pred, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
                if s1_ok
                else None
            )
            p0_sha_by_arm[arm] = p0_sha

            ptxt = render_stage2_rls_prompt(arm="R", task_markdown=task_md, canonical_p0=s1_pred)
            pf = output_dir / f"arm_{arm}" / "tasks" / tid / "prompt.txt"
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_text(ptxt, encoding="utf-8")
            psha = sha256_file(pf)
            prompt_sha_by_arm[arm] = psha
            phys_key_by_arm[arm] = (
                compute_physical_execution_key(
                    model_profile=spec.profile_name,
                    task_id=tid,
                    base_sha=base_sha,
                    task_md_sha256=task_md_sha,
                    prompt_sha256=psha,
                    p0_sha256=p0_sha,
                    mount_mode="bare_free_review",
                    rollout_limit_tokens=120_000,
                    timeout_seconds=900,
                )
                if s1_ok
                else None
            )

        rng = random.Random(f"{seed}|{spec.profile_name}|{tid}")
        order = list(TIMING_ABLATION_ARMS)
        rng.shuffle(order)

        items.append({
            "task_id": tid,
            "dataset": str(row["dataset"]),
            "base_sha": base_sha,
            "stage1_task_dir": str(tdir),
            "task_md_sha256": task_md_sha,
            "p0_by_arm": p0_by_arm,
            "prerequisite_p0_sealed_by_arm": p0_sealed_by_arm,
            "p0_sha256_by_arm": p0_sha_by_arm,
            "arm_execution_order": order,
            "prompt_sha256_by_arm": prompt_sha_by_arm,
            "physical_key_by_arm": phys_key_by_arm,
        })

    plan_doc = {
        "schema": "v53-phase45-timing-plan-v1",
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "model_profile": spec.profile_name,
        "budget_regime": "phase45_250k_plus_120k",
        "arms": list(TIMING_ABLATION_ARMS),
        "arm_configs": arm_cfgs,
        "task_count": len(items),
        "items": items,
    }
    write_json(output_dir / "phase45-timing-plan.json", plan_doc)
    return plan_doc
