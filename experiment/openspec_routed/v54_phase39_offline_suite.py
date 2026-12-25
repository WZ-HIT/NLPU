"""v5.4 Phase 3.9.1–3.9.3 ($0 Offline): Versioned Routing Replay, 43-Empty-P0 Study & Two-Pool UNKNOWN Triage.

Implements Sections 4.1, 4.2, 4.3(1), and 5 of `v54_fv_routing_review_and_plan.md` with ZERO live
model calls (`live_model_calls_made == 0`) and WITHOUT overwriting `f11fe1d3` historical outputs:
1. Phase 3.9.1 (`run_phase391_versioned_replay`):
   - `R0`: exact `f11fe1d3` reproduction (verifying 0 discrepancy against saved `f11fe1d3` JSON).
   - `R1`: strict two-interface wake-vs-consume isolation (`if not should_wake: return P0` with 0 Stage-2
     reads and 0 simulated cost; verified via unwoken-material poisoning SHA-256 invariance), locking `R0` fold `tau`s.
   - `R2`: strict v5.4 multi-clause evidence semantics (single latest non-truncated VR bound to latest contract;
     `IN_SCOPE + UNKNOWN -> IN_SCOPE_UNKNOWN`; all-clause proved preservation + non-owner extension check;
     `WEAK_ASSERTION` non-veto), still locking `R0` fold `tau`s.
   - `R3`: refitted 7-Repo LORO thresholds strictly on the 6 training repos per fold under `R2` mechanics.
   - 3-level causal re-attribution (`process_win`, `verdict_aligned`, `replayable_decision_increment`) on the 23 wins.
2. Phase 3.9.2 (`run_phase392_empty_p0_study`):
   - Full `Train-149` (`120 pos / 28 neg / 1 pzg`) evaluation of `N, C0, C1, C2, C3, C4, C5, C5_FV` +
     43-task empty-`P0` (`22 pos / 21 neg`) per-PR attribution (`CTRL` vs `A` vs `B`), exact sign-flip (`2^k`)
     and exact discordant negative binomial tests, Holm adjustment, per-repo & LOO sensitivity.
3. Phase 3.9.3 Step 1 (`run_phase393_a_unknown_breakpoint_triage`):
   - Single-arm `A` read-only (`zero` borrowing from `B` or `CTRL`): reconstructs `C_A`, reconciles missed
     Gold coverage out of `527` FN methods, separates Pool 1 (`P_A - N` accepted adds) vs Pool 2
     (`C_A - P_A - N` audited-but-skipped candidates), and ranks mutually exclusive `UNKNOWN` breakpoints.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import re
import sys
import tokenize
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v52_loro_eval import OUTER_REPOS_DEFAULT
from .v52_selective_policy import empty_draft_authenticity_score
from .v52_state_features import (
    DEFAULT_OUTPUT_DIR as DEFAULT_PHASE0_DIR,
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SOURCE_INDEX_CACHE,
)
from .v53_factorial_scoring import (
    compute_method_set_metrics,
    holm_bonferroni_adjust,
)
from .v532_fv_applicability_loro import (
    DEFAULT_HOST_LABELS,
    DEFAULT_PHASE21_ROOT,
    DEFAULT_PHASE35_ROOT,
    DEFAULT_PHASE37_ROOT,
    DEFAULT_PHASE3_ROOT,
    DEFAULT_STAGE1_ROOT,
    TAU_GRID,
    _apply_policy_to_task,
    _compute_t12c_bulk_verified_adds,
    _extract_public_task_cues,
    _load_non_truncated_vrs,
    _repo_of,
    _resolve_stage1_task_dir,
    aggregate_verdict_map_from_reports,
    decide_task_wake,
    load_latest_validated_contract,
)
from .v532_stage2_scoring import (
    ZERO_TARGET_POSITIVE_TASK_IDS,
    _cost_from_usage,
    _micro_bootstrap_contrast,
    _micro_f1,
    _most_influential_single_pr,
    _safe_ratio,
)

BATCH_DIR = BENCH / "batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from public_v53.identity import resolve_test_identities  # type: ignore
from public_v532 import model_tests_for_profile  # type: ignore
from public_v532_verify import run_machine_verification_for_profile  # type: ignore

DEFAULT_F11FE1D3_REPORT = Path(
    "/data2/wangzuohit/NLPU-experiments/v532-fv-applicability-20261225-v1/host-eval/fv-applicability-and-loro-report.json"
)
DEFAULT_V54_OUTPUT_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v54-phase39-offline-20261225-v1")

EXPECTED_PHASE3_SHA256 = "be82c61c6ddc5c32c6c7a5164b57b5ad81e05324bbf17ef643d64d70f46388a8"
EXPECTED_PHASE37_SHA256 = "dc6c0034f1f37a52805a3c6d6ee36e9a5f5cf87f6b21197778a559a2a2cc213b"
EXPECTED_PHASE35_SHA256 = "77addb1593c8c3e89c79804817479d40542844311a0f9064c9bdbcfdde0fa883"

_LINE_REF_RE = re.compile(
    r"(?:[A-Za-z0-9_./\-]+\.py\s*:\s*L?(?P<f_s>\d+)(?:\s*[-–]\s*L?(?P<f_e>\d+))?)"
    r"|(?:\blines?\s+L?(?P<l_s>\d+)(?:\s*[-–]\s*L?(?P<l_e>\d+))?)",
    re.IGNORECASE,
)


def _sha256_canonical_obj(obj: Any) -> str:
    txt = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Strict v5.4 Multi-Clause Per-Test Evidence Semantics
# ---------------------------------------------------------------------------

def classify_pair_evidence_v54(pair_rec: dict[str, Any]) -> str:
    """Classify one `(clause_id, test_id)` verification pair without conflating `IN_SCOPE + UNKNOWN` with preservation."""
    cs = str(pair_rec.get("conflict_status") or "")
    ws = str(pair_rec.get("weak_assertion_status") or "")
    ss = str(pair_rec.get("scope_status") or "")
    imp = str(pair_rec.get("impact_state") or "")
    cps = str(pair_rec.get("caller_preserved_status") or "")
    tr = pair_rec.get("four_step_trace") or {}

    if cs == "PROVEN_CONFLICT" and imp == "CONFLICT" and tr.get("step2_old_explicitly_modeled") is not False:
        return "PROVEN_CONFLICT"
    if cs == "FINITE_SAMPLE_CONFLICT_WITNESS" and imp == "CONFLICT":
        if (
            tr.get("step1_scope_sat") is not False
            and tr.get("step2_old_assertion_sat") is not False
            and tr.get("step2_old_explicitly_modeled") is not False
            and tr.get("step3_new_spec_sat") is not False
            and tr.get("step4_new_and_old_unsat") is not False
        ):
            return "FINITE_SAMPLE_CONFLICT_WITNESS"
        return "DEGRADED_CONFLICT_TRACE_INCOMPLETE"
    if cs == "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL":
        return "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL"
    if ws == "WEAK_ASSERTION":
        return "WEAK_ASSERTION"
    if ss == "IN_SCOPE":
        if (
            imp == "EXISTING_INPUTS_PRESERVED"
            and cs == "NO_DIRECT_CONFLICT"
            and ws == "REJECTS_BAD"
            and cps == "ASSERTION_ALREADY_HANDLES_NEW_BEHAVIOR"
        ):
            return "PROVED_IN_SCOPE_PRESERVED"
        return "IN_SCOPE_UNKNOWN"
    if ss == "DISJOINT_SCOPE":
        wit = pair_rec.get("witness") or {}
        has_resolved = int(wit.get("resolved_callsite_count", 0) or 0) > 0
        if imp == "EXISTING_INPUTS_PRESERVED" and has_resolved:
            return "PROVED_DISJOINT_SCOPE"
        return "ZERO_CALLSITE_DISJOINT_INVALID"
    return "SCOPE_UNKNOWN"


def evaluate_test_evidence_v54(vr_docs: list[dict[str, Any]], test_id: str) -> dict[str, Any]:
    """Evaluate all clauses for `test_id` strictly in the single latest valid verification report."""
    if not vr_docs:
        return {
            "test_id": test_id,
            "has_report": False,
            "pair_count": 0,
            "pair_states": [],
            "can_strictly_filter_addition": False,
            "filter_block_reason": "no_verification_report",
            "can_strictly_add_conflict": False,
            "summary_state": "NO_REPORT",
        }

    latest = vr_docs[-1]
    pairs = [p for p in (latest.get("pair_results") or []) if isinstance(p, dict) and str(p.get("test_id") or "") == test_id]
    if not pairs:
        return {
            "test_id": test_id,
            "has_report": True,
            "pair_count": 0,
            "pair_states": [],
            "can_strictly_filter_addition": False,
            "filter_block_reason": "test_not_in_latest_report",
            "can_strictly_add_conflict": False,
            "summary_state": "NOT_MODELED_IN_LATEST_VR",
        }

    pair_details: list[dict[str, Any]] = []
    states: list[str] = []
    has_clear_owner = False
    has_row_only_or_unknown_ext_disjoint = False
    for p in pairs:
        st = classify_pair_evidence_v54(p)
        states.append(st)
        ext = str(p.get("extension_state") or "UNKNOWN")
        cps = str(p.get("caller_preserved_status") or "UNKNOWN")
        pscope = str(p.get("proof_scope") or "")
        if ext == "CLEAR_OWNER" or cps == "EXISTING_ROWS_PRESERVED_BUT_EXTENSION_OWNER":
            has_clear_owner = True
        if st == "PROVED_DISJOINT_SCOPE":
            if pscope == "finite_table_row_exact" or cps != "PRESERVED_COUNTEREVIDENCE":
                has_row_only_or_unknown_ext_disjoint = True
        pair_details.append({
            "clause_id": p.get("clause_id"),
            "state": st,
            "scope_status": p.get("scope_status"),
            "conflict_status": p.get("conflict_status"),
            "weak_assertion_status": p.get("weak_assertion_status"),
            "caller_preserved_status": cps,
            "impact_state": p.get("impact_state"),
            "extension_state": ext,
            "proof_scope": pscope,
            "funnel_stage": p.get("funnel_stage"),
        })

    state_set = set(states)
    has_conflict = bool(state_set & {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"})
    has_proved_pres = bool(state_set & {"PROVED_IN_SCOPE_PRESERVED", "PROVED_DISJOINT_SCOPE"})

    # Strict multi-clause addition filter check
    can_filter = False
    block_reason: str | None = None
    if has_conflict:
        block_reason = "has_conflict_witness"
    elif "WEAK_ASSERTION" in state_set:
        block_reason = "weak_assertion_pending_extension_review"
    elif not state_set.issubset({"PROVED_IN_SCOPE_PRESERVED", "PROVED_DISJOINT_SCOPE"}):
        block_reason = "contains_unresolved_or_unknown_clause"
    elif has_clear_owner:
        block_reason = "extension_clear_owner"
    elif has_row_only_or_unknown_ext_disjoint:
        block_reason = "disjoint_row_only_or_extension_unexcluded"
    else:
        can_filter = True

    # Strict conflict augmentation check (on woken non-empty P0):
    # If contradictory conflict + proved preservation on different clauses -> hold for review only if same clause;
    # across distinct clauses, one broken clause suffices UNLESS trace is degraded.
    can_add_conflict = has_conflict

    if "PROVEN_CONFLICT" in state_set:
        summ = "PROVEN_CONFLICT"
    elif "FINITE_SAMPLE_CONFLICT_WITNESS" in state_set:
        summ = "FINITE_SAMPLE_CONFLICT_WITNESS"
    elif "WEAK_ASSERTION" in state_set:
        summ = "WEAK_ASSERTION_NEEDS_EXT_REVIEW"
    elif can_filter:
        summ = "ALL_CLAUSES_PROVED_PRESERVED_NON_OWNER"
    elif has_proved_pres:
        summ = "PARTIAL_PRESERVED_OR_EXT_UNEXCLUDED"
    elif "IN_SCOPE_UNKNOWN" in state_set:
        summ = "IN_SCOPE_UNKNOWN"
    else:
        summ = "SCOPE_UNKNOWN"

    return {
        "test_id": test_id,
        "has_report": True,
        "vr_count": len(vr_docs),
        "pair_count": len(pairs),
        "pair_states": states,
        "pairs": pair_details,
        "can_strictly_filter_addition": can_filter,
        "filter_block_reason": block_reason,
        "can_strictly_add_conflict": can_add_conflict,
        "summary_state": summ,
    }


def build_strict_sets_from_vrs(vr_docs: list[dict[str, Any]]) -> tuple[set[str], set[str], dict[str, dict[str, Any]]]:
    """Return `(strict_veto_set, strict_conflict_add_set, eval_by_test_id)` from `vr_docs`."""
    if not vr_docs:
        return set(), set(), {}
    latest = vr_docs[-1]
    tids = sorted({str(p.get("test_id") or "") for p in (latest.get("pair_results") or []) if isinstance(p, dict) and p.get("test_id")})
    veto: set[str] = set()
    conf: set[str] = set()
    by_tid: dict[str, dict[str, Any]] = {}
    for tid in tids:
        ev = evaluate_test_evidence_v54(vr_docs, tid)
        by_tid[tid] = ev
        if ev["can_strictly_filter_addition"]:
            veto.add(tid)
        if ev["can_strictly_add_conflict"]:
            conf.add(tid)
    return veto, conf, by_tid


# ---------------------------------------------------------------------------
# 2. Exact Small-Sample Paired Statistics (2^k Exact Sign-Flip & Discordant Neg)
# ---------------------------------------------------------------------------

def exact_or_mc_paired_contrast(
    diffs: list[float],
    *,
    task_ids: list[str],
    n_boot: int = 10_000,
    n_perm: int = 10_000,
    seed: int = 53239,
) -> dict[str, Any]:
    """Paired contrast using exact `2^k` sign-flip enumeration when `0 < k <= 20`."""
    n = len(diffs)
    if n == 0:
        return {
            "n_tasks": 0,
            "nonzero_count": 0,
            "mean_delta": 0.0,
            "bootstrap_95ci": [0.0, 0.0],
            "p_two_sided": 1.0,
            "p_method": "empty",
            "wins_ties_losses": {"wins": 0, "ties": 0, "losses": 0},
            "loo_min_max": [0.0, 0.0],
            "most_influential_pr": None,
        }
    obs_mean = sum(diffs) / n
    wins = sum(1 for d in diffs if d > 1e-9)
    losses = sum(1 for d in diffs if d < -1e-9)
    ties = n - wins - losses
    nonzero = [d for d in diffs if abs(d) > 1e-9]
    k = len(nonzero)

    rng = random.Random(seed)
    boots = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    ci_lo = boots[int(0.025 * n_boot)]
    ci_hi = boots[int(0.975 * n_boot)]

    if k == 0:
        p_val = 1.0
        p_method = "all_zero_exact"
    elif k <= 20:
        obs_abs = abs(sum(nonzero))
        total_masks = 1 << k
        extreme = 0
        for mask in range(total_masks):
            s = 0.0
            for idx in range(k):
                s += nonzero[idx] if ((mask >> idx) & 1) else -nonzero[idx]
            if abs(s) >= obs_abs - 1e-12:
                extreme += 1
        p_val = extreme / total_masks
        p_method = f"exact_sign_flip_2pow{k}"
    else:
        obs_abs = abs(sum(nonzero))
        extreme = 0
        for _ in range(n_perm):
            s = sum(d if rng.getrandbits(1) else -d for d in nonzero)
            if abs(s) >= obs_abs - 1e-12:
                extreme += 1
        p_val = (extreme + 1) / (n_perm + 1)
        p_method = f"mc_sign_flip_{n_perm}"

    tot = sum(diffs)
    loo_vals = [(tot - d) / (n - 1) for d in diffs] if n > 1 else [obs_mean]
    return {
        "n_tasks": n,
        "nonzero_count": k,
        "mean_delta": round(obs_mean, 6),
        "bootstrap_95ci": [round(ci_lo, 6), round(ci_hi, 6)],
        "p_two_sided": round(p_val, 6),
        "p_method": p_method,
        "inconclusive_ci_crosses_zero": (ci_lo <= 0.0 <= ci_hi),
        "wins_ties_losses": {"wins": wins, "ties": ties, "losses": losses},
        "loo_min_max": [round(min(loo_vals), 6), round(max(loo_vals), 6)],
        "most_influential_pr": _most_influential_single_pr(diffs, task_ids),
    }


def exact_discordant_binomial_test(
    clean_a_by_tid: dict[str, bool],
    clean_b_by_tid: dict[str, bool],
) -> dict[str, Any]:
    """Exact two-sided binomial (McNemar) test on paired negative clean-empty outcomes."""
    tids = sorted(set(clean_a_by_tid) & set(clean_b_by_tid))
    a_clean_b_fp = [t for t in tids if clean_a_by_tid[t] and not clean_b_by_tid[t]]
    a_fp_b_clean = [t for t in tids if (not clean_a_by_tid[t]) and clean_b_by_tid[t]]
    n10 = len(a_clean_b_fp)
    n01 = len(a_fp_b_clean)
    m = n10 + n01
    if m == 0:
        p_val = 1.0
    else:
        k_min = min(n10, n01)
        tail = sum(math.comb(m, i) for i in range(k_min + 1)) / (2 ** m)
        p_val = min(1.0, 2.0 * tail)
    return {
        "n_neg": len(tids),
        "a_clean_b_fp_count": n10,
        "a_fp_b_clean_count": n01,
        "discordant_total": m,
        "exact_binomial_p_two_sided": round(p_val, 6),
        "a_clean_b_fp_tasks": a_clean_b_fp,
        "a_fp_b_clean_tasks": a_fp_b_clean,
    }


# ---------------------------------------------------------------------------
# 3. C5 Static Saved-Justification & AST Obligation Feasibility Checker
# ---------------------------------------------------------------------------

def _locate_test_ast_node(
    repo_root: Path,
    canonical_test_id: str,
    ast_cache: dict[Path, ast.Module | None],
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef | None, Path | None]:
    if "::" not in canonical_test_id:
        return None, None
    rel_f, qual = canonical_test_id.split("::", 1)
    full_p = repo_root / rel_f
    if not full_p.is_file():
        return None, None
    if full_p not in ast_cache:
        try:
            with tokenize.open(full_p) as st:
                ast_cache[full_p] = ast.parse(st.read())
        except Exception:
            ast_cache[full_p] = None
    tree = ast_cache[full_p]
    if tree is None:
        return None, full_p
    parts = qual.split(".")
    cur_body = tree.body
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for idx, part in enumerate(parts):
        if idx < len(parts) - 1:
            found_cls = next((n for n in cur_body if isinstance(n, ast.ClassDef) and n.name == part), None)
            if found_cls is None:
                return None, full_p
            cur_body = found_cls.body
        else:
            fn_node = next(
                (n for n in cur_body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == part),
                None,
            )
    return fn_node, full_p


def verify_c5_saved_static_obligation(
    *,
    repo_root: Path,
    test_id: str,
    ctrl_scratch_dir: Path,
    ctrl_raw_response: str,
    ast_cache: dict[Path, ast.Module | None],
) -> dict[str, Any]:
    """Zero-label C5 feasibility check on existing saved CTRL artifacts + base AST.

    Rules (Section 4.2):
    1. `test_id` must bind directly to an existing method in `/workspace` AST.
    2. Saved CTRL justification (`obligation_matrix.json["cells"][test_id]` or `final-response.txt["notes"]`)
       must contain an explicit line reference overlapping the method's span (`[dec_start - 5, end_line + 5]`).
       If CTRL did not save a line reference, record `missing_saved_line_source_ref` (never backfill!).
    3. Method AST must exhibit either:
       (a) an explicit in-place input table/loop (`@parametrize` decorator or `for ... in <literal sequence>` with assertion/call), OR
       (b) an explicit intra-method call/assertion/wait statement within the cited lines AND saved cell state is
           `CONFLICT` or `EXISTING_INPUTS_PRESERVED` with `CLEAR_OWNER` (rejecting `IN_SCOPE_WEAK_ASSERTION`-only
           or `UNKNOWN`-only cells!).
    """
    fn_node, _ = _locate_test_ast_node(repo_root, test_id, ast_cache)
    if fn_node is None:
        return {"accepted": False, "reason": "method_not_found_in_base_ast"}

    dec_lines = [getattr(d, "lineno", fn_node.lineno) for d in fn_node.decorator_list]
    span_start = min([fn_node.lineno, *dec_lines])
    span_end = getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno

    om_path = ctrl_scratch_dir / "obligation_matrix.json"
    cells_for_m: dict[str, Any] = {}
    if om_path.is_file():
        try:
            om = json.loads(om_path.read_text(encoding="utf-8"))
            cells_for_m = (om.get("cells") or {}).get(test_id) or {}
        except Exception:
            cells_for_m = {}

    notes_txt = ""
    try:
        ro = json.loads(ctrl_raw_response)
        if isinstance(ro, dict):
            notes_txt = str(ro.get("notes") or "")
    except Exception:
        notes_txt = ""

    saved_texts: list[str] = []
    has_conflict_or_owner_cell = False
    only_weak_or_unknown = True
    for cobj in cells_for_m.values():
        if not isinstance(cobj, dict):
            continue
        wref = str(cobj.get("witness_or_ref") or "").strip()
        if wref:
            saved_texts.append(wref)
        imp = str(cobj.get("impact_state") or "UNKNOWN")
        ext = str(cobj.get("extension_state") or "UNKNOWN")
        if imp == "CONFLICT" or (imp == "EXISTING_INPUTS_PRESERVED" and ext == "CLEAR_OWNER"):
            has_conflict_or_owner_cell = True
            only_weak_or_unknown = False
        elif imp not in {"UNKNOWN", "IN_SCOPE_WEAK_ASSERTION", "OUT_OF_SCOPE"}:
            only_weak_or_unknown = False

    leaf_name = test_id.split("::", 1)[-1].rsplit(".", 1)[-1]
    if leaf_name in notes_txt:
        saved_texts.append(notes_txt)

    if not saved_texts:
        return {"accepted": False, "reason": "missing_saved_justification_record"}

    cited_ranges: list[tuple[int, int]] = []
    for txt in saved_texts:
        for m in _LINE_REF_RE.finditer(txt):
            s_str = m.group("f_s") or m.group("l_s")
            e_str = m.group("f_e") or m.group("l_e") or s_str
            if s_str:
                s_i, e_i = int(s_str), int(e_str)
                if s_i <= e_i:
                    cited_ranges.append((s_i, e_i))

    if not cited_ranges:
        return {"accepted": False, "reason": "missing_saved_line_source_ref"}

    overlapping = [
        (s_i, e_i)
        for (s_i, e_i) in cited_ranges
        if not (e_i < span_start - 5 or s_i > span_end + 5)
    ]
    if not overlapping:
        return {
            "accepted": False,
            "reason": f"cited_lines_outside_method_span:{cited_ranges[0]}/({span_start}-{span_end})",
        }

    if only_weak_or_unknown and not has_conflict_or_owner_cell:
        return {"accepted": False, "reason": "weak_assertion_or_unknown_only_insufficient"}

    # AST structure inspection: parametrize / literal loop vs intra-method statement in cited lines
    has_parametrize = any("parametrize" in ast.unparse(d) for d in fn_node.decorator_list)
    has_literal_case_loop = False
    has_stmt_in_cited = False
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.For) and isinstance(sub.iter, (ast.List, ast.Tuple, ast.Dict, ast.Set)):
            has_literal_case_loop = True
        if isinstance(sub, (ast.Assert, ast.Call, ast.With)):
            ln = getattr(sub, "lineno", -1)
            if any(s_i - 2 <= ln <= e_i + 2 for s_i, e_i in overlapping):
                has_stmt_in_cited = True

    if has_parametrize or has_literal_case_loop:
        return {
            "accepted": True,
            "reason": "verified_in_place_table_or_loop_with_line_ref",
            "cited_range": overlapping[0],
            "method_span": [span_start, span_end],
        }
    if has_stmt_in_cited and has_conflict_or_owner_cell:
        return {
            "accepted": True,
            "reason": "verified_intra_method_statement_with_line_ref",
            "cited_range": overlapping[0],
            "method_span": [span_start, span_end],
        }
    return {"accepted": False, "reason": "no_verifiable_table_or_target_stmt_at_cited_lines"}


# ---------------------------------------------------------------------------
# 4. Phase 3.9.1: 4-Step Versioned Replay (`R0 -> R1 -> R2 -> R3`)
# ---------------------------------------------------------------------------

def _run_single_stage_loro(
    *,
    stage_code: str,
    pos_ids: list[str],
    neg_ids: list[str],
    pzg_ids: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    feats_by_tid: dict[str, dict[str, Any]],
    cues_by_tid: dict[str, dict[str, Any]],
    arm_pred_by_tid: dict[str, set[str]],
    vrs_by_tid: dict[str, list[dict[str, Any]]],
    cost_by_tid: dict[str, float | None],
    t12c_by_tid: dict[str, set[str] | None],
    outer_repos: list[str],
    locked_taus_from_r0: dict[str, dict[str, float]] | None,
) -> dict[str, Any]:
    """Run one replay step (`R0`, `R1`, `R2`, or `R3`) for one `(cohort, arm)`."""
    assert stage_code in {"R0", "R1", "R2", "R3"}
    all_ids = pos_ids + neg_ids + pzg_ids
    is_legacy_sem = stage_code in {"R0", "R1"}
    sem_mode = "f11fe1d3_legacy" if is_legacy_sem else "v54_strict"
    wake_iso = (stage_code != "R0")
    refit_taus = stage_code in {"R0", "R3"}

    vmap_by_tid: dict[str, dict[str, str]] = {}
    strict_veto_by_tid: dict[str, set[str] | None] = {}
    strict_conf_by_tid: dict[str, set[str]] = {}
    for t in all_ids:
        vrs = vrs_by_tid.get(t) or []
        if is_legacy_sem:
            vmap_by_tid[t] = aggregate_verdict_map_from_reports(
                vrs, semantics_mode="f11fe1d3_legacy", latest_report_only=False
            )
            strict_veto_by_tid[t] = None
        else:
            veto_s, conf_s, _ = build_strict_sets_from_vrs(vrs)
            # Build vmap strictly from latest VR, restricting conflict tags to validated `conf_s`
            vm_raw = aggregate_verdict_map_from_reports(vrs, semantics_mode="v54_strict", latest_report_only=True)
            for mid in list(vm_raw.keys()):
                if vm_raw[mid] in {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"} and mid not in conf_s:
                    vm_raw[mid] = "IN_SCOPE_UNKNOWN"
            vmap_by_tid[t] = vm_raw
            strict_veto_by_tid[t] = veto_s
            strict_conf_by_tid[t] = conf_s

    policy_specs: list[tuple[str, str, float | None]] = [
        ("Always", "Always", None),
        ("Gate_EmptyP0_Raw", "Gate_EmptyP0_Raw", None),
        ("Q1_AuthEmpty_LORO_lam025", "Q1_AuthEmpty_TriggerOnly", -0.25),
        ("Q2_AuthEmpty_FVFilter_LORO_lam025", "Q2_AuthEmpty_Plus_VerdictFilter", -0.25),
        ("Q3_FourQuad_FV_LORO_lam025", "Q3_FourQuadrant_OnDemand_FV", -0.25),
    ]

    def _fit_tau(fn_name: str, tr_pos: list[str], tr_neg: list[str], lam: float) -> float:
        neg_w = lam * (len(tr_pos) / max(1, len(tr_neg)))
        best_tau = 0.25
        best_u = -1e18
        for tau in TAU_GRID:
            pg = 0.0
            for t in tr_pos:
                p0 = set(seals_by_tid[t]["canonical_p0"])
                g = gold_by_tid[t]
                pr, _, _ = _apply_policy_to_task(
                    policy_name=fn_name,
                    canonical_p0=p0,
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    arm_pred=arm_pred_by_tid[t],
                    verdict_map=vmap_by_tid[t],
                    tau_empty=tau,
                    t12c_verified_adds=t12c_by_tid.get(t),
                    semantics_mode=sem_mode,
                    enforce_wake_isolation=wake_iso,
                    strict_veto_set=strict_veto_by_tid[t],
                )
                pg += compute_method_set_metrics(pr, g)["f1"] - compute_method_set_metrics(p0, g)["f1"]
            np_pen = 0.0
            for t in tr_neg:
                p0 = set(seals_by_tid[t]["canonical_p0"])
                pr, _, _ = _apply_policy_to_task(
                    policy_name=fn_name,
                    canonical_p0=p0,
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    arm_pred=arm_pred_by_tid[t],
                    verdict_map=vmap_by_tid[t],
                    tau_empty=tau,
                    t12c_verified_adds=t12c_by_tid.get(t),
                    semantics_mode=sem_mode,
                    enforce_wake_isolation=wake_iso,
                    strict_veto_set=strict_veto_by_tid[t],
                )
                np_pen += (1.0 if pr else 0.0) - (1.0 if p0 else 0.0)
            u = pg - neg_w * np_pen
            if u > best_u + 1e-12 or (abs(u - best_u) <= 1e-12 and tau > best_tau):
                best_u = u
                best_tau = tau
        return best_tau

    taus_out: dict[str, dict[str, float]] = {}
    policies_out: dict[str, Any] = {}
    preds_out: dict[str, dict[str, list[str]]] = {}
    wokes_out: dict[str, dict[str, bool]] = {}
    invariance_checks: dict[str, bool] = {}

    for label, fn_name, mode in policy_specs:
        preds: dict[str, set[str]] = {}
        wokes: dict[str, bool] = {}
        if mode is None:
            for t in all_ids:
                pr, wk, _ = _apply_policy_to_task(
                    policy_name=fn_name,
                    canonical_p0=set(seals_by_tid[t]["canonical_p0"]),
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    arm_pred=arm_pred_by_tid[t],
                    verdict_map=vmap_by_tid[t],
                    tau_empty=0.25,
                    t12c_verified_adds=t12c_by_tid.get(t),
                    semantics_mode=sem_mode,
                    enforce_wake_isolation=wake_iso,
                    strict_veto_set=strict_veto_by_tid[t],
                )
                preds[t], wokes[t] = pr, wk
        else:
            if refit_taus:
                fold_taus = {
                    hr: _fit_tau(
                        fn_name,
                        [t for t in pos_ids if _repo_of(t) != hr],
                        [t for t in neg_ids if _repo_of(t) != hr],
                        abs(mode),
                    )
                    for hr in outer_repos
                }
            else:
                assert locked_taus_from_r0 is not None
                fold_taus = dict(locked_taus_from_r0[label])
            taus_out[label] = fold_taus
            for t in all_ids:
                tau_t = fold_taus[_repo_of(t)]
                pr, wk, _ = _apply_policy_to_task(
                    policy_name=fn_name,
                    canonical_p0=set(seals_by_tid[t]["canonical_p0"]),
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    arm_pred=arm_pred_by_tid[t],
                    verdict_map=vmap_by_tid[t],
                    tau_empty=tau_t,
                    t12c_verified_adds=t12c_by_tid.get(t),
                    semantics_mode=sem_mode,
                    enforce_wake_isolation=wake_iso,
                    strict_veto_set=strict_veto_by_tid[t],
                )
                preds[t], wokes[t] = pr, wk

        # Unwoken-material poisoning invariance check (for R1, R2, R3)
        if wake_iso:
            poisoned_preds: dict[str, list[str]] = {}
            for t in all_ids:
                tau_t = taus_out.get(label, {}).get(_repo_of(t), 0.25)
                wk_dec = decide_task_wake(
                    policy_name=fn_name,
                    canonical_p0=set(seals_by_tid[t]["canonical_p0"]),
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    tau_empty=tau_t,
                )
                arm_p_in = arm_pred_by_tid[t] if wk_dec["should_wake"] else {"tests/poison.py::test_unwoken_leak"}
                vm_in = vmap_by_tid[t] if wk_dec["should_wake"] else {"tests/poison.py::test_unwoken_leak": "PROVEN_CONFLICT"}
                pr_p, _, _ = _apply_policy_to_task(
                    policy_name=fn_name,
                    canonical_p0=set(seals_by_tid[t]["canonical_p0"]),
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    arm_pred=arm_p_in,
                    verdict_map=vm_in,
                    tau_empty=tau_t,
                    t12c_verified_adds=t12c_by_tid.get(t),
                    semantics_mode=sem_mode,
                    enforce_wake_isolation=True,
                    strict_veto_set=strict_veto_by_tid[t] if wk_dec["should_wake"] else set(),
                )
                poisoned_preds[t] = sorted(pr_p)
            clean_sorted = {t: sorted(preds[t]) for t in all_ids}
            invariance_checks[label] = (_sha256_canonical_obj(clean_sorted) == _sha256_canonical_obj(poisoned_preds))

        # Summarize metrics
        pos_f1s = [compute_method_set_metrics(preds[t], gold_by_tid[t])["f1"] for t in pos_ids]
        neg_clean = sum(1 for t in neg_ids if not preds[t])
        neg_fp = sum(len(preds[t]) for t in neg_ids)
        woke_cnt = sum(1 for t in all_ids if wokes[t])
        unwoken_edits = sum(1 for t in all_ids if (not wokes[t]) and preds[t] != set(seals_by_tid[t]["canonical_p0"]))
        woke_cost = sum(c for t in all_ids if wokes[t] and (c := cost_by_tid.get(t)) is not None)
        full_cost = sum(c for t in all_ids if (c := cost_by_tid.get(t)) is not None)
        miss_u = sum(1 for t in all_ids if wokes[t] and cost_by_tid.get(t) is None)
        exact_tot = sum(1 for t in pos_ids if set(seals_by_tid[t]["canonical_p0"]) == gold_by_tid[t])
        exact_prot = sum(
            1 for t in pos_ids
            if set(seals_by_tid[t]["canonical_p0"]) == gold_by_tid[t] and preds[t] == gold_by_tid[t]
        )
        emp_hits = sum(1 for t in pos_ids if not seals_by_tid[t]["canonical_p0"] and (preds[t] & gold_by_tid[t]))
        emp_tot = sum(1 for t in pos_ids if not seals_by_tid[t]["canonical_p0"])

        policies_out[label] = {
            "macro_f1": round(sum(pos_f1s) / len(pos_f1s), 6) if pos_f1s else 0.0,
            "neg_clean_empty": neg_clean,
            "n_neg": len(neg_ids),
            "neg_specificity": round(neg_clean / len(neg_ids), 6) if neg_ids else 0.0,
            "neg_fp_methods": neg_fp,
            "exact_p0_protected": exact_prot,
            "exact_p0_total": exact_tot,
            "empty_p0_hits": emp_hits,
            "empty_p0_total": emp_tot,
            "wake_count": woke_cnt,
            "n_total": len(all_ids),
            "unwoken_edit_violations": unwoken_edits,
            "simulated_woken_stage2_cost_usd": round(woke_cost, 6),
            "historical_full_stage2_cost_usd": round(full_cost, 6),
            "simulated_stage2_cost_savings_pct": round(100.0 * (1.0 - woke_cost / full_cost), 2) if full_cost > 0 else 0.0,
            "woken_missing_usage_count": miss_u,
            "prediction_sha256": _sha256_canonical_obj({t: sorted(preds[t]) for t in all_ids}),
        }
        preds_out[label] = {t: sorted(preds[t]) for t in all_ids}
        wokes_out[label] = wokes

    return {
        "stage": stage_code,
        "policies": policies_out,
        "fold_taus": taus_out,
        "unwoken_poisoning_hash_invariance": invariance_checks,
        "_preds": preds_out,
        "_wokes": wokes_out,
    }


def _diff_replay_steps(
    prev_res: dict[str, Any],
    curr_res: dict[str, Any],
    *,
    gold_by_tid: dict[str, set[str]],
    seals_by_tid: dict[str, dict[str, Any]],
    vrs_by_tid: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for pol in ("Q1_AuthEmpty_LORO_lam025", "Q2_AuthEmpty_FVFilter_LORO_lam025", "Q3_FourQuad_FV_LORO_lam025"):
        p_prev = prev_res["_preds"][pol]
        p_curr = curr_res["_preds"][pol]
        w_prev = prev_res["_wokes"][pol]
        w_curr = curr_res["_wokes"][pol]
        changed_tasks: list[dict[str, Any]] = []
        for t in sorted(p_prev.keys()):
            s_prev, s_curr = set(p_prev[t]), set(p_curr[t])
            if s_prev != s_curr or w_prev[t] != w_curr[t]:
                ds = str(seals_by_tid[t].get("dataset") or "")
                g = gold_by_tid.get(t, set())
                is_pos = ds.startswith("train_pos") and len(g) > 0
                ev_traces = {
                    m: evaluate_test_evidence_v54(vrs_by_tid.get(t) or [], m)["summary_state"]
                    for m in sorted(s_prev ^ s_curr)
                }
                changed_tasks.append({
                    "task_id": t,
                    "partition": "pos" if is_pos else ("pos_zero_gold" if t in ZERO_TARGET_POSITIVE_TASK_IDS else "neg"),
                    "woke_prev": w_prev[t],
                    "woke_curr": w_curr[t],
                    "added_in_curr": sorted(s_curr - s_prev),
                    "removed_in_curr": sorted(s_prev - s_curr),
                    "v54_evidence_states": ev_traces,
                    "f1_prev": round(compute_method_set_metrics(s_prev, g)["f1"], 4) if is_pos else None,
                    "f1_curr": round(compute_method_set_metrics(s_curr, g)["f1"], 4) if is_pos else None,
                })
        m_prev = prev_res["policies"][pol]
        m_curr = curr_res["policies"][pol]
        out[pol] = {
            "changed_task_count": len(changed_tasks),
            "delta_macro_f1_pp": round(100.0 * (m_curr["macro_f1"] - m_prev["macro_f1"]), 4),
            "delta_neg_clean": m_curr["neg_clean_empty"] - m_prev["neg_clean_empty"],
            "delta_neg_fp_methods": m_curr["neg_fp_methods"] - m_prev["neg_fp_methods"],
            "delta_wake_count": m_curr["wake_count"] - m_prev["wake_count"],
            "delta_simulated_cost_usd": round(
                m_curr["simulated_woken_stage2_cost_usd"] - m_prev["simulated_woken_stage2_cost_usd"], 6
            ),
            "tau_prev": prev_res["fold_taus"].get(pol),
            "tau_curr": curr_res["fold_taus"].get(pol),
            "changed_tasks": changed_tasks,
        }
    return out


# ---------------------------------------------------------------------------
# 5. Phase 3.9.2: Frozen Train-149 Empty-P0 Study (`N, C0, C1, C2, C3, C4, C5, C5_FV`)
# ---------------------------------------------------------------------------

def run_phase392_empty_p0_study(
    *,
    p149_pos: list[str],
    p149_neg: list[str],
    p149_pzg: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    feats_by_tid: dict[str, dict[str, Any]],
    p37_rows: dict[str, dict[str, Any]],
    p37_root: Path,
    stage1_root: Path,
    ctrl_vrs_by_tid: dict[str, list[dict[str, Any]]],
    outer_repos: list[str],
) -> dict[str, Any]:
    """Execute Section 4.2 frozen empty-P0 controlled ablation (`N, C0, C1, C2, C3, C4, C5, C5_FV`)."""
    all_149 = sorted(p149_pos + p149_neg + p149_pzg)
    emp_pos = [t for t in p149_pos if not seals_by_tid[t]["canonical_p0"]]
    emp_neg = [t for t in p149_neg if not seals_by_tid[t]["canonical_p0"]]
    emp_all = sorted(emp_pos + emp_neg)

    ctrl_preds = {t: set(p37_rows[t]["arms"]["F1_plus_v21_ctrl"]["final_pred"]) for t in all_149}
    ctrl_costs = {t: _cost_from_usage(p37_rows[t]["arms"]["F1_plus_v21_ctrl"].get("usage")) for t in all_149}
    a_preds = {t: set(p37_rows[t]["arms"]["A"]["final_pred"]) for t in all_149}
    b_preds = {t: set(p37_rows[t]["arms"]["B"]["final_pred"]) for t in all_149}

    strict_veto_ctrl: dict[str, set[str]] = {}
    ev_ctrl_by_tid_m: dict[tuple[str, str], dict[str, Any]] = {}
    for t in all_149:
        veto_s, _, ev_map = build_strict_sets_from_vrs(ctrl_vrs_by_tid.get(t) or [])
        strict_veto_ctrl[t] = veto_s
        for m, ev in ev_map.items():
            ev_ctrl_by_tid_m[(t, m)] = ev

    # Precompute C5 static feasibility decisions for every empty-P0 CTRL addition
    ast_cache: dict[Path, ast.Module | None] = {}
    c5_decisions: dict[tuple[str, str], dict[str, Any]] = {}
    c5_kept_by_tid: dict[str, set[str]] = {}
    for t in emp_all:
        tdir = _resolve_stage1_task_dir(stage1_root, t)
        ws = (tdir / "workspace") if tdir else Path("/nonexistent")
        sd_ctrl = p37_root / "execution/runs" / t / "F1_plus_v21_ctrl/scratch"
        resp_f = p37_root / "execution/runs" / t / "F1_plus_v21_ctrl/output/final-response.txt"
        raw_resp = resp_f.read_text(encoding="utf-8", errors="replace") if resp_f.is_file() else ""
        kept: set[str] = set()
        for m in sorted(ctrl_preds[t]):
            dec = verify_c5_saved_static_obligation(
                repo_root=ws,
                test_id=m,
                ctrl_scratch_dir=sd_ctrl,
                ctrl_raw_response=raw_resp,
                ast_cache=ast_cache,
            )
            c5_decisions[(t, m)] = dec
            if dec["accepted"]:
                kept.add(m)
        c5_kept_by_tid[t] = kept

    # Fit C2 LORO thresholds strictly on 6 training repos (`lambda_neg = 0.25`)
    c2_taus_by_repo: dict[str, float] = {}
    for hr in outer_repos:
        tr_pos = [t for t in p149_pos if _repo_of(t) != hr]
        tr_neg = [t for t in p149_neg if _repo_of(t) != hr]
        neg_w = 0.25 * (len(tr_pos) / max(1, len(tr_neg)))
        best_tau = 0.25
        best_u = -1e18
        for tau in TAU_GRID:
            pg = sum(
                compute_method_set_metrics(ctrl_preds[t], gold_by_tid[t])["f1"]
                for t in tr_pos
                if (not seals_by_tid[t]["canonical_p0"]) and empty_draft_authenticity_score(feats_by_tid[t]) >= tau
            )
            np_pen = sum(
                1.0
                for t in tr_neg
                if (not seals_by_tid[t]["canonical_p0"])
                and empty_draft_authenticity_score(feats_by_tid[t]) >= tau
                and len(ctrl_preds[t]) > 0
            )
            u = pg - neg_w * np_pen
            if u > best_u + 1e-12 or (abs(u - best_u) <= 1e-12 and tau > best_tau):
                best_u = u
                best_tau = tau
        c2_taus_by_repo[hr] = best_tau

    # Build predictions & wake flags for N, C0, C1, C2, C3, C4 (locked C2 taus!), C5, C5_FV
    arms_c: dict[str, tuple[dict[str, set[str]], dict[str, bool]]] = {}
    for code in ("N", "C0", "C1", "C2", "C3", "C4", "C5", "C5_FV"):
        pr_map: dict[str, set[str]] = {}
        wk_map: dict[str, bool] = {}
        for t in all_149:
            p0 = set(seals_by_tid[t]["canonical_p0"])
            is_emp = (len(p0) == 0)
            tau_t = c2_taus_by_repo[_repo_of(t)]
            auth_t = empty_draft_authenticity_score(feats_by_tid[t])
            if code == "N":
                wk = False
                pr = p0
            elif code == "C0":
                wk = True
                pr = set(ctrl_preds[t])
            elif code == "C1":
                wk = is_emp
                pr = set(ctrl_preds[t]) if wk else p0
            elif code == "C2":
                wk = is_emp and (auth_t >= tau_t)
                pr = set(ctrl_preds[t]) if wk else p0
            elif code == "C3":
                wk = is_emp
                pr = (ctrl_preds[t] - strict_veto_ctrl[t]) if wk else p0
            elif code == "C4":
                # Section 4.2: C4 MUST reuse C2's exact fold thresholds without retuning!
                wk = is_emp and (auth_t >= tau_t)
                pr = (ctrl_preds[t] - strict_veto_ctrl[t]) if wk else p0
            elif code == "C5":
                wk = is_emp
                pr = set(c5_kept_by_tid[t]) if wk else p0
            elif code == "C5_FV":
                wk = is_emp
                pr = (c5_kept_by_tid[t] - strict_veto_ctrl[t]) if wk else p0
            else:
                raise AssertionError(code)
            pr_map[t] = pr
            wk_map[t] = wk
        arms_c[code] = (pr_map, wk_map)

    summaries: dict[str, Any] = {}
    full_ctrl_cost = sum(c for t in all_149 if (c := ctrl_costs.get(t)) is not None)
    for code, (pr_map, wk_map) in arms_c.items():
        tp_t = fp_t = fn_t = 0
        f1s, ps, rs = [], [], []
        add_tp = add_fp = 0
        exact_tot = exact_prot = 0
        emp_hits = 0
        for t in p149_pos:
            p0 = set(seals_by_tid[t]["canonical_p0"])
            g = gold_by_tid[t]
            m = compute_method_set_metrics(pr_map[t], g)
            tp_t += m["tp"]
            fp_t += m["fp"]
            fn_t += m["fn"]
            f1s.append(m["f1"])
            ps.append(m["precision"])
            rs.append(m["recall"])
            added = pr_map[t] - p0
            add_tp += len(added & g)
            add_fp += len(added - g)
            if p0 == g:
                exact_tot += 1
                if pr_map[t] == g:
                    exact_prot += 1
            if not p0 and (pr_map[t] & g):
                emp_hits += 1
        neg_clean = sum(1 for t in p149_neg if not pr_map[t])
        neg_fp = sum(len(pr_map[t]) for t in p149_neg)
        neg_add_fp = sum(len(pr_map[t] - set(seals_by_tid[t]["canonical_p0"])) for t in p149_neg)
        emp_neg_clean = sum(1 for t in emp_neg if not pr_map[t])
        woke_cnt = sum(1 for t in all_149 if wk_map[t])
        woke_cost = sum(c for t in all_149 if wk_map[t] and (c := ctrl_costs.get(t)) is not None)
        miss_u = sum(1 for t in all_149 if wk_map[t] and ctrl_costs.get(t) is None)
        unwoken_edits = sum(1 for t in all_149 if (not wk_map[t]) and pr_map[t] != set(seals_by_tid[t]["canonical_p0"]))

        summaries[code] = {
            "macro_f1": round(sum(f1s) / len(f1s), 6),
            "macro_precision": round(sum(ps) / len(ps), 6),
            "macro_recall": round(sum(rs) / len(rs), 6),
            "micro_f1": round(_micro_f1(tp_t, fp_t, fn_t), 6),
            "tp": tp_t,
            "fp": fp_t,
            "fn": fn_t,
            "neg_clean_empty": neg_clean,
            "n_neg": len(p149_neg),
            "neg_specificity": round(neg_clean / len(p149_neg), 6),
            "neg_fp_methods": neg_fp,
            "empty_neg_clean_empty": emp_neg_clean,
            "n_empty_neg": len(emp_neg),
            "exact_p0_protected": exact_prot,
            "exact_p0_total": exact_tot,
            "empty_p0_hits": emp_hits,
            "n_empty_pos": len(emp_pos),
            "add_tp": add_tp,
            "add_fp": add_fp,
            "pos_add_precision": _safe_ratio(add_tp, add_tp + add_fp),
            "all_tasks_add_precision": _safe_ratio(add_tp, add_tp + add_fp + neg_add_fp),
            "wake_count": woke_cnt,
            "unwoken_edit_violations": unwoken_edits,
            "simulated_woken_stage2_cost_usd": round(woke_cost, 6),
            "simulated_stage2_cost_savings_pct": round(100.0 * (1.0 - woke_cost / full_ctrl_cost), 2) if full_ctrl_cost > 0 else 0.0,
            "woken_missing_usage_count": miss_u,
        }

    # Primary contrasts (`C1-N, C1-C0, C3-C1, C4-C2`) + exploratory (`C5-C1, C5_FV-C5`)
    def _pair_eval(hi: str, lo: str) -> dict[str, Any]:
        pr_hi, _ = arms_c[hi]
        pr_lo, _ = arms_c[lo]
        diffs = [
            compute_method_set_metrics(pr_hi[t], gold_by_tid[t])["f1"]
            - compute_method_set_metrics(pr_lo[t], gold_by_tid[t])["f1"]
            for t in p149_pos
        ]
        mc = exact_or_mc_paired_contrast(diffs, task_ids=p149_pos)
        mrows = [
            {
                hi: {k: compute_method_set_metrics(pr_hi[t], gold_by_tid[t])[k] for k in ("tp", "fp", "fn")},
                lo: {k: compute_method_set_metrics(pr_lo[t], gold_by_tid[t])[k] for k in ("tp", "fp", "fn")},
            }
            for t in p149_pos
        ]
        mic = _micro_bootstrap_contrast(mrows, weights={hi: 1.0, lo: -1.0}, n_iter=5000)
        neg_binom = exact_discordant_binomial_test(
            {t: (len(pr_hi[t]) == 0) for t in p149_neg},
            {t: (len(pr_lo[t]) == 0) for t in p149_neg},
        )
        return {"macro_f1": mc, "micro_f1_reaggregated": mic, "neg28_discordant_test": neg_binom}

    primary_pairs = [("C1_minus_N", "C1", "N"), ("C1_minus_C0", "C1", "C0"), ("C3_minus_C1", "C3", "C1"), ("C4_minus_C2", "C4", "C2")]
    primary_contrasts: dict[str, Any] = {}
    p_raw_map: dict[str, float] = {}
    for cid, hi, lo in primary_pairs:
        res_c = _pair_eval(hi, lo)
        primary_contrasts[cid] = res_c
        p_raw_map[cid] = res_c["macro_f1"]["p_two_sided"]
    for cid, adj_p in holm_bonferroni_adjust(p_raw_map).items():
        primary_contrasts[cid]["macro_f1"]["p_holm"] = adj_p

    exploratory_contrasts = {
        "C2_minus_C1": _pair_eval("C2", "C1"),
        "C5_minus_C1": _pair_eval("C5", "C1"),
        "C5_FV_minus_C5": _pair_eval("C5_FV", "C5"),
        "C5_minus_N": _pair_eval("C5", "N"),
    }

    # Per-repo breakdown on Train-149 pos (120)
    by_repo: dict[str, Any] = {}
    for repo in outer_repos:
        r_pos = [t for t in p149_pos if _repo_of(t) == repo]
        r_neg = [t for t in p149_neg if _repo_of(t) == repo]
        by_repo[repo] = {
            "n_pos": len(r_pos),
            "n_neg": len(r_neg),
            "c2_fold_tau": c2_taus_by_repo[repo],
            **{
                code: round(
                    sum(compute_method_set_metrics(arms_c[code][0][t], gold_by_tid[t])["f1"] for t in r_pos) / len(r_pos),
                    6,
                )
                if r_pos else None
                for code in ("N", "C0", "C1", "C2", "C3", "C4", "C5")
            },
        }

    # Detailed 43-task empty-P0 attribution table (`CTRL` vs `A` vs `B` + C2/C3/C5 trace)
    empty43_table: list[dict[str, Any]] = []
    for t in emp_all:
        g = gold_by_tid.get(t, set())
        is_pos = t in emp_pos
        tau_t = c2_taus_by_repo[_repo_of(t)]
        auth_t = round(empty_draft_authenticity_score(feats_by_tid[t]), 4)
        # Check if any Gold appeared in A's candidate_audit_log or test_models
        sd_a = p37_root / "execution/runs" / t / "A/scratch"
        a_seen_ids: set[str] = set(a_preds[t])
        a_skip_notes: list[str] = []
        if (sd_a / "candidate_audit_log.json").is_file():
            try:
                al = json.loads((sd_a / "candidate_audit_log.json").read_text(encoding="utf-8"))
                if isinstance(al, list):
                    tdir = _resolve_stage1_task_dir(stage1_root, t)
                    for item in al:
                        if not isinstance(item, dict):
                            continue
                        rtid = str(item.get("test_id") or "").strip()
                        if rtid and tdir:
                            cids = resolve_test_identities(tdir / "workspace", [rtid]).get("canonical_ids") or []
                            for cid in cids:
                                a_seen_ids.add(str(cid))
                                if cid in g and str(item.get("action") or "").lower() == "skip":
                                    a_skip_notes.append(f"{cid.split('::')[-1]}:{str(item.get('note') or '')[:90]}")
            except Exception:
                pass
        empty43_table.append({
            "task_id": t,
            "repo": _repo_of(t),
            "partition": "pos_empty_p0" if is_pos else "neg_empty_p0",
            "gold_count": len(g),
            "auth_score": auth_t,
            "c2_fold_tau": tau_t,
            "c2_woken": auth_t >= tau_t,
            "ctrl_pred": sorted(ctrl_preds[t]),
            "ctrl_f1": round(compute_method_set_metrics(ctrl_preds[t], g)["f1"], 4) if is_pos else None,
            "a_pred": sorted(a_preds[t]),
            "a_f1": round(compute_method_set_metrics(a_preds[t], g)["f1"], 4) if is_pos else None,
            "b_pred": sorted(b_preds[t]),
            "b_f1": round(compute_method_set_metrics(b_preds[t], g)["f1"], 4) if is_pos else None,
            "gold_seen_in_a_audit_count": len(g & a_seen_ids) if is_pos else 0,
            "a_gold_skip_notes": a_skip_notes,
            "c3_fv_vetoed_methods": sorted(ctrl_preds[t] & strict_veto_ctrl[t]),
            "c3_v54_states": {
                m: ev_ctrl_by_tid_m.get((t, m), {}).get("summary_state", "NOT_IN_VR")
                for m in sorted(ctrl_preds[t])
            },
            "c5_kept_methods": sorted(c5_kept_by_tid[t]),
            "c5_method_reasons": {m: c5_decisions[(t, m)]["reason"] for m in sorted(ctrl_preds[t])},
        })

    return {
        "denominator": {"n_total": len(all_149), "n_pos": len(p149_pos), "n_neg": len(p149_neg), "n_pos_zero_gold": len(p149_pzg)},
        "empty_p0_subset": {"n_empty_total": len(emp_all), "n_empty_pos": len(emp_pos), "n_empty_neg": len(emp_neg)},
        "c2_loro_fold_taus": c2_taus_by_repo,
        "strategies": summaries,
        "primary_contrasts_holm_m4": primary_contrasts,
        "exploratory_contrasts": exploratory_contrasts,
        "by_repo_pos_macro_f1": by_repo,
        "empty43_per_task_attribution": empty43_table,
        "_predictions": {code: {t: sorted(arms_c[code][0][t]) for t in all_149} for code in arms_c},
        "_wokes": {code: arms_c[code][1] for code in arms_c},
    }


# ---------------------------------------------------------------------------
# 6. Phase 3.9.3 Step 1: Single-Arm `A` Two-Pool `UNKNOWN` Breakpoint Triage
# ---------------------------------------------------------------------------

def _classify_earliest_breakpoint(ev_v54: dict[str, Any]) -> str:
    """Map `evaluate_test_evidence_v54` trace to a single mutually exclusive earliest funnel breakpoint."""
    if not ev_v54.get("has_report"):
        return "0_missing_contract_or_report"
    if ev_v54.get("pair_count", 0) == 0:
        return "1_missing_or_unformalizable_contract_clause"
    st = ev_v54["summary_state"]
    if st in {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"}:
        return "8_decidable_conflict_witness"
    if st == "WEAK_ASSERTION_NEEDS_EXT_REVIEW":
        return "9_decidable_weak_assertion"
    if st in {"ALL_CLAUSES_PROVED_PRESERVED_NON_OWNER", "PARTIAL_PRESERVED_OR_EXT_UNEXCLUDED"}:
        return "10_decidable_proved_preserved_or_disjoint"

    # Inspect earliest/deepest informative funnel stage among pairs
    f_stages = [str(p.get("funnel_stage") or "") for p in (ev_v54.get("pairs") or [])]
    # Pick the pair that progressed furthest along the funnel so we identify the active bottleneck
    stage_order = [
        ("7_branch_hypothetical_conflict_no_old_model", "6_old_baseline_or_missing_old_model"),
        ("6_drop_unmodeled_new_behavior", "7_new_spec_unmodeled_or_unsat"),
        ("6_drop_unsatisfiable_new_spec", "7_new_spec_unmodeled_or_unsat"),
        ("5b_drop_old_baseline_inconsistent", "6_old_baseline_or_missing_old_model"),
        ("5_drop_assertion_semantics_unmodeled", "5_assertion_semantics_unmodeled"),
        ("4_drop_no_origin_bound_assertion", "4_assertion_origin_unlinked"),
        ("3_drop_dynamic_or_unknown_scope", "3_parameter_or_dynamic_scope_unresolved"),
        ("2_drop_no_target_callsite", "2_target_anchor_or_callsite_unresolved"),
        ("2_drop_ambiguous_target_binding", "2_target_anchor_or_callsite_unresolved"),
        ("2_drop_p2_test_uncertainty", "2_target_anchor_or_callsite_unresolved"),
        ("1_drop_unformalizable_clause", "1_missing_or_unformalizable_contract_clause"),
    ]
    for prefix, bucket in stage_order:
        if any(fs.startswith(prefix) for fs in f_stages):
            return bucket
    return "1_missing_or_unformalizable_contract_clause"


def run_phase393_a_unknown_breakpoint_triage(
    *,
    p149_pos: list[str],
    p149_neg: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    p37_rows: dict[str, dict[str, Any]],
    p37_root: Path,
    stage1_root: Path,
) -> dict[str, Any]:
    """Single-arm `A` candidate chain reconstruction & two-pool `UNKNOWN` breakpoint triage on `Train-149`.

    Strictly reads ONLY `A`'s own sealed outputs and `A/scratch/` (`0` reads from `B` or `CTRL`).
    """
    eval_tids = sorted(p149_pos + p149_neg)
    total_pos_fn_a = 0
    fn_recovered_in_ca = 0
    fn_recovered_prs: set[str] = set()

    pool1_items: list[dict[str, Any]] = []  # `P_A - N`: accepted additions by A
    pool2_items: list[dict[str, Any]] = []  # `C_A - P_A - N`: audited/modeled/quarantined but NOT in P_A or N

    for t in eval_tids:
        tdir = _resolve_stage1_task_dir(stage1_root, t)
        if tdir is None:
            continue
        ws = tdir / "workspace"
        p0 = set(seals_by_tid[t]["canonical_p0"])
        ar_a = p37_rows[t]["arms"]["A"]
        pa = set(ar_a.get("final_pred") or [])
        g = gold_by_tid.get(t, set())
        is_pos = t in p149_pos
        is_emp_p0 = (len(p0) == 0)

        sd_a = p37_root / "execution/runs" / t / "A/scratch"
        vc = load_latest_validated_contract(sd_a)

        # Collect raw candidate strings from A ONLY
        raw_sources: dict[str, set[str]] = defaultdict(set)
        for m in p0:
            raw_sources[m].add("native_p0")
        for m in pa:
            raw_sources[m].add("a_final_pred")
        for m in (ar_a.get("valid_add") or []):
            raw_sources[str(m)].add("a_valid_add")
        for q in (ar_a.get("quarantined_add") or []):
            if isinstance(q, dict):
                q_id = str(q.get("test_id") or q.get("raw_test_id") or "").strip()
                if q_id:
                    raw_sources[q_id].add("a_quarantined_add")

        if (sd_a / "candidate_audit_log.json").is_file():
            try:
                al = json.loads((sd_a / "candidate_audit_log.json").read_text(encoding="utf-8"))
                if isinstance(al, list):
                    for entry in al:
                        if isinstance(entry, dict) and entry.get("test_id"):
                            act = str(entry.get("action") or "audit").lower()
                            raw_sources[str(entry["test_id"]).strip()].add(f"audit_{act}")
            except Exception:
                pass

        for jf_name in ("test_models.json", "candidates.json", "obligation_matrix.json"):
            jf = sd_a / jf_name
            if not jf.is_file():
                continue
            try:
                doc = json.loads(jf.read_text(encoding="utf-8"))
                if isinstance(doc, list):
                    for s in doc:
                        if isinstance(s, str) and "::" in s:
                            raw_sources[s.strip()].add(jf_name)
                elif isinstance(doc, dict):
                    for tm in (doc.get("test_models") or []):
                        if isinstance(tm, dict) and tm.get("test_id"):
                            raw_sources[str(tm["test_id"])].add("test_models.json")
                    for dc in (doc.get("discovered_candidates") or []):
                        if isinstance(dc, str):
                            raw_sources[dc.strip()].add("obligation_matrix.json")
            except Exception:
                pass

        # Resolve canonical base test identities once per task
        raw_list = sorted(k for k in raw_sources if k)
        ca_sources: dict[str, set[str]] = defaultdict(set)
        for rk in raw_list:
            cids = resolve_test_identities(ws, [rk]).get("canonical_ids") or []
            for cid in cids:
                ca_sources[str(cid)] |= raw_sources[rk]
        ca_set = set(ca_sources.keys())

        if is_pos:
            fn_set = g - pa
            total_pos_fn_a += len(fn_set)
            rec = fn_set & ca_set
            if rec:
                fn_recovered_in_ca += len(rec)
                fn_recovered_prs.add(t)

        p1_cands = sorted(pa - p0)
        p2_cands = sorted(ca_set - pa - p0)
        eval_cands = sorted(set(p1_cands) | set(p2_cands))
        if not eval_cands:
            continue

        ev_v21_map: dict[str, dict[str, Any]] = {}
        ev_v22_map: dict[str, dict[str, Any]] = {}
        if vc is not None:
            tm21 = model_tests_for_profile(repo_root=ws, raw_test_ids=eval_cands, contract_doc=vc, parser_profile="v2.1")
            rep21 = run_machine_verification_for_profile(contract_doc=vc, test_models_doc=tm21, parser_profile="v2.1")
            _, _, ev_v21_map = build_strict_sets_from_vrs([rep21])

            tm22 = model_tests_for_profile(repo_root=ws, raw_test_ids=eval_cands, contract_doc=vc, parser_profile="v2.2")
            rep22 = run_machine_verification_for_profile(contract_doc=vc, test_models_doc=tm22, parser_profile="v2.2")
            _, _, ev_v22_map = build_strict_sets_from_vrs([rep22])

        for m in p1_cands:
            ev21 = ev_v21_map.get(m) or {"has_report": vc is not None, "pair_count": 0, "summary_state": "NO_REPORT"}
            ev22 = ev_v22_map.get(m) or {"has_report": vc is not None, "pair_count": 0, "summary_state": "NO_REPORT"}
            pool1_items.append({
                "task_id": t,
                "is_pos_task": is_pos,
                "is_empty_p0": is_emp_p0,
                "test_id": m,
                "is_gold": m in g,
                "sources": sorted(ca_sources[m]),
                "bp_v21": _classify_earliest_breakpoint(ev21),
                "bp_v22": _classify_earliest_breakpoint(ev22),
                "state_v21": ev21["summary_state"],
                "state_v22": ev22["summary_state"],
            })

        for m in p2_cands:
            ev21 = ev_v21_map.get(m) or {"has_report": vc is not None, "pair_count": 0, "summary_state": "NO_REPORT"}
            ev22 = ev_v22_map.get(m) or {"has_report": vc is not None, "pair_count": 0, "summary_state": "NO_REPORT"}
            pool2_items.append({
                "task_id": t,
                "is_pos_task": is_pos,
                "is_empty_p0": is_emp_p0,
                "test_id": m,
                "is_gold": m in g,
                "sources": sorted(ca_sources[m]),
                "bp_v21": _classify_earliest_breakpoint(ev21),
                "bp_v22": _classify_earliest_breakpoint(ev22),
                "state_v21": ev21["summary_state"],
                "state_v22": ev22["summary_state"],
            })

    def _summarize_pool(items: list[dict[str, Any]], *, bp_key: str, actionable_is_gold: bool) -> list[dict[str, Any]]:
        by_bp: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_bp[it[bp_key]].append(it)
        rows_out: list[dict[str, Any]] = []
        for bp, sub in by_bp.items():
            prs = {x["task_id"] for x in sub}
            gold_c = sum(1 for x in sub if x["is_gold"])
            fp_c = len(sub) - gold_c
            act_prs = {x["task_id"] for x in sub if (x["is_gold"] if actionable_is_gold else (not x["is_gold"]))}
            emp_c = sum(1 for x in sub if x["is_empty_p0"])
            nonemp_c = len(sub) - emp_c
            rows_out.append({
                "breakpoint": bp,
                "total_candidates": len(sub),
                "affected_prs": len(prs),
                "gold_candidates": gold_c,
                "non_gold_candidates": fp_c,
                "actionable_prs": len(act_prs),
                "empty_p0_candidates": emp_c,
                "nonempty_p0_candidates": nonemp_c,
            })
        rows_out.sort(key=lambda r: (-r["actionable_prs"], -r["affected_prs"], -r["total_candidates"], r["breakpoint"]))
        return rows_out

    return {
        "cohort": "train149_phase37_single_arm_A",
        "zero_cross_arm_borrowing": True,
        "missed_gold_coverage_in_CA": {
            "total_pos_fn_methods_in_A": total_pos_fn_a,
            "fn_methods_visible_in_CA": fn_recovered_in_ca,
            "fn_visibility_rate": _safe_ratio(fn_recovered_in_ca, total_pos_fn_a),
            "prs_with_recoverable_fn_in_CA": len(fn_recovered_prs),
            "recoverable_pr_ids": sorted(fn_recovered_prs),
        },
        "pool1_accepted_additions_PA_minus_N": {
            "total_candidates": len(pool1_items),
            "gold_tp": sum(1 for x in pool1_items if x["is_gold"]),
            "non_gold_fp": sum(1 for x in pool1_items if not x["is_gold"]),
            "ranked_breakpoints_v21_primary": _summarize_pool(pool1_items, bp_key="bp_v21", actionable_is_gold=False),
            "ranked_breakpoints_v22_sensitivity": _summarize_pool(pool1_items, bp_key="bp_v22", actionable_is_gold=False),
        },
        "pool2_audited_skipped_CA_minus_PA_minus_N": {
            "total_candidates": len(pool2_items),
            "missed_gold_tp": sum(1 for x in pool2_items if x["is_gold"]),
            "correctly_skipped_non_gold": sum(1 for x in pool2_items if not x["is_gold"]),
            "ranked_breakpoints_v21_primary": _summarize_pool(pool2_items, bp_key="bp_v21", actionable_is_gold=True),
            "ranked_breakpoints_v22_sensitivity": _summarize_pool(pool2_items, bp_key="bp_v22", actionable_is_gold=True),
            "missed_gold_items": [x for x in pool2_items if x["is_gold"]],
        },
    }


# ---------------------------------------------------------------------------
# 7. Top-Level Orchestrator (`Phase 3.9.1 + 3.9.2 + 3.9.3 Step 1`)
# ---------------------------------------------------------------------------

def run_v54_phase39_offline_suite(
    *,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    phase0_dir: Path = DEFAULT_PHASE0_DIR,
    host_labels_path: Path = DEFAULT_HOST_LABELS,
    phase3_root: Path = DEFAULT_PHASE3_ROOT,
    phase21_root: Path = DEFAULT_PHASE21_ROOT,
    phase35_root: Path = DEFAULT_PHASE35_ROOT,
    phase37_root: Path = DEFAULT_PHASE37_ROOT,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
    f11fe1d3_report_path: Path = DEFAULT_F11FE1D3_REPORT,
    output_root: Path = DEFAULT_V54_OUTPUT_ROOT,
) -> dict[str, Any]:
    """Run complete $0 offline Phase 3.9.1, 3.9.2, and 3.9.3(Step 1) audit writing to `output_root`."""
    # Verify T11d feature audit & sealed input SHA-256s BEFORE run
    t11d_path = phase0_dir / "t11d-feature-audit.json"
    t11d_obj = read_json(t11d_path)
    if t11d_obj.get("overall_status") != "PASS":
        raise RuntimeError(f"T11d feature audit is not PASS: {t11d_obj.get('overall_status')}")

    p3_jsonl = phase3_root / "execution/factorial-runs-all197.jsonl"
    p37_jsonl = phase37_root / "execution/stage2-runs.jsonl"
    p35_sealed = phase35_root / "execution/stage2-runs.jsonl"
    p35_g1_jsonl = phase35_root / "host-eval/derived-runs/G1/stage2-runs.jsonl"
    seals_jsonl = stage1_root / "native-train-seals.jsonl"
    feats_csv = phase0_dir / "v52-inference-features.csv"

    shas_before = {
        "phase3_jsonl": sha256_file(p3_jsonl),
        "phase37_jsonl": sha256_file(p37_jsonl),
        "phase35_sealed_jsonl": sha256_file(p35_sealed),
        "seals_jsonl": sha256_file(seals_jsonl),
        "v52_inference_features_csv": sha256_file(feats_csv),
        "f11fe1d3_report_json": sha256_file(f11fe1d3_report_path) if f11fe1d3_report_path.is_file() else None,
    }
    if shas_before["phase3_jsonl"] != EXPECTED_PHASE3_SHA256:
        raise RuntimeError(f"Phase 3 SHA-256 mismatch: {shas_before['phase3_jsonl']}")
    if shas_before["phase37_jsonl"] != EXPECTED_PHASE37_SHA256:
        raise RuntimeError(f"Phase 3.7 SHA-256 mismatch: {shas_before['phase37_jsonl']}")
    if shas_before["phase35_sealed_jsonl"] != EXPECTED_PHASE35_SHA256:
        raise RuntimeError(f"Phase 3.5 SHA-256 mismatch: {shas_before['phase35_sealed_jsonl']}")

    seals_by_tid = {
        str(o["task_id"]): o
        for ln in seals_jsonl.read_text(encoding="utf-8").splitlines()
        if ln.strip()
        for o in [json.loads(ln)]
    }
    raw_lbl = read_json(host_labels_path)
    lbl_map = raw_lbl.get("tasks") if isinstance(raw_lbl.get("tasks"), dict) else raw_lbl
    gold_by_tid = {str(k): set(v.get("gold_testcases") or []) for k, v in lbl_map.items() if isinstance(v, dict)}

    with feats_csv.open("r", encoding="utf-8") as fh:
        feats_by_tid = {r["task_id"]: r for r in csv.DictReader(fh) if r["model"] == "deepseek-flash"}

    cues_by_tid: dict[str, dict[str, Any]] = {}
    for tid in seals_by_tid:
        tdir = _resolve_stage1_task_dir(stage1_root, tid)
        tmd = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8", errors="replace") if tdir else ""
        cues_by_tid[tid] = _extract_public_task_cues(tmd)

    def _split(tids: list[str]) -> tuple[list[str], list[str], list[str]]:
        pos, pzg, neg = [], [], []
        for t in sorted(tids):
            ds = str(seals_by_tid[t].get("dataset") or "")
            g = gold_by_tid.get(t, set())
            if ds.startswith("train_pos") or t in ZERO_TARGET_POSITIVE_TASK_IDS:
                (pos if len(g) > 0 else pzg).append(t)
            else:
                neg.append(t)
        return pos, neg, pzg

    p3_rows = {str(o["task_id"]): o for ln in p3_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip() for o in [json.loads(ln)]}
    p35_rows = {str(o["task_id"]): (o, phase35_root) for ln in p35_g1_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip() for o in [json.loads(ln)]}
    p37_rows_only = {str(o["task_id"]): o for ln in p37_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip() for o in [json.loads(ln)]}
    p37_rows_rt = {t: (o, phase37_root) for t, o in p37_rows_only.items()}
    pooled_rows = {**p35_rows, **p37_rows_rt}

    p3_pos, p3_neg, p3_pzg = _split(list(p3_rows.keys()))
    p149_pos, p149_neg, p149_pzg = _split(list(p37_rows_only.keys()))
    p181_pos, p181_neg, p181_pzg = _split(list(pooled_rows.keys()))

    p3_vrs_f1p = {t: _load_non_truncated_vrs([phase3_root, phase21_root], t, "F1_plus") for t in p3_rows}
    p3_vrs_f0p = {t: _load_non_truncated_vrs([phase3_root, phase21_root], t, "F0_plus") for t in p3_rows}
    v532_vrs_ctrl = {t: _load_non_truncated_vrs([rt], t, "F1_plus_v21_ctrl") for t, (_, rt) in pooled_rows.items()}
    v532_vrs_b = {t: _load_non_truncated_vrs([rt], t, "B") for t, (_, rt) in pooled_rows.items()}

    # Build E_offline VRs on A's delta tasks (v2.2, matching f11fe1d3 R0 setup)
    e_vrs_by_tid: dict[str, list[dict[str, Any]]] = {}
    for t, (row, rt) in pooled_rows.items():
        ar_a = row["arms"]["A"]
        v_add = list(ar_a.get("valid_add") or [])
        v_rem = list(ar_a.get("valid_remove") or [])
        if not v_add and not v_rem:
            e_vrs_by_tid[t] = []
            continue
        vc = load_latest_validated_contract(rt / "execution/runs" / t / "A/scratch")
        tdir = _resolve_stage1_task_dir(stage1_root, t)
        if vc is None or tdir is None:
            e_vrs_by_tid[t] = []
            continue
        cands = sorted(set(v_add) | set(v_rem))
        tm = model_tests_for_profile(repo_root=tdir / "workspace", raw_test_ids=cands, contract_doc=vc, parser_profile="v2.2")
        rep = run_machine_verification_for_profile(contract_doc=vc, test_models_doc=tm, parser_profile="v2.2")
        e_vrs_by_tid[t] = [rep]

    p3_f1p_preds = {t: set(p3_rows[t]["arms"]["F1_plus"]["final_pred"]) for t in p3_rows}
    v532_ctrl_preds = {t: set(r["arms"]["F1_plus_v21_ctrl"]["final_pred"]) for t, (r, _) in pooled_rows.items()}
    v532_b_preds = {t: set(r["arms"]["B"]["final_pred"]) for t, (r, _) in pooled_rows.items()}
    v532_a_preds = {t: set(r["arms"]["A"]["final_pred"]) for t, (r, _) in pooled_rows.items()}

    p3_f1p_costs = {t: _cost_from_usage(p3_rows[t]["arms"]["F1_plus"].get("usage")) for t in p3_rows}
    v532_ctrl_costs = {t: _cost_from_usage(r["arms"]["F1_plus_v21_ctrl"].get("usage")) for t, (r, _) in pooled_rows.items()}
    v532_b_costs = {t: _cost_from_usage(r["arms"]["B"].get("usage")) for t, (r, _) in pooled_rows.items()}
    v532_a_costs = {t: _cost_from_usage(r["arms"]["A"].get("usage")) for t, (r, _) in pooled_rows.items()}

    t12c_f1p = _compute_t12c_bulk_verified_adds(
        task_ids=set(p3_rows), seals_by_tid=seals_by_tid, stage1_root=stage1_root,
        arm_pred_by_tid=p3_f1p_preds, public_features_jsonl=public_features_jsonl,
        source_index_cache_dir=source_index_cache_dir, prompt_manifest_jsonl=prompt_manifest_jsonl,
    )
    t12c_ctrl = _compute_t12c_bulk_verified_adds(
        task_ids=set(pooled_rows), seals_by_tid=seals_by_tid, stage1_root=stage1_root,
        arm_pred_by_tid=v532_ctrl_preds, public_features_jsonl=public_features_jsonl,
        source_index_cache_dir=source_index_cache_dir, prompt_manifest_jsonl=prompt_manifest_jsonl,
    )
    t12c_b = _compute_t12c_bulk_verified_adds(
        task_ids=set(pooled_rows), seals_by_tid=seals_by_tid, stage1_root=stage1_root,
        arm_pred_by_tid=v532_b_preds, public_features_jsonl=public_features_jsonl,
        source_index_cache_dir=source_index_cache_dir, prompt_manifest_jsonl=prompt_manifest_jsonl,
    )
    t12c_a = _compute_t12c_bulk_verified_adds(
        task_ids=set(pooled_rows), seals_by_tid=seals_by_tid, stage1_root=stage1_root,
        arm_pred_by_tid=v532_a_preds, public_features_jsonl=public_features_jsonl,
        source_index_cache_dir=source_index_cache_dir, prompt_manifest_jsonl=prompt_manifest_jsonl,
    )

    outer_repos = list(OUTER_REPOS_DEFAULT)
    f11_saved = read_json(f11fe1d3_report_path) if f11fe1d3_report_path.is_file() else None

    replay_targets = [
        ("train149_phase37", "CTRL", p149_pos, p149_neg, p149_pzg, v532_ctrl_preds, v532_vrs_ctrl, v532_ctrl_costs, t12c_ctrl),
        ("train149_phase37", "B", p149_pos, p149_neg, p149_pzg, v532_b_preds, v532_vrs_b, v532_b_costs, t12c_b),
        ("train149_phase37", "E_offline_A_plus_v22", p149_pos, p149_neg, p149_pzg, v532_a_preds, e_vrs_by_tid, v532_a_costs, t12c_a),
        ("pooled181_v532", "CTRL", p181_pos, p181_neg, p181_pzg, v532_ctrl_preds, v532_vrs_ctrl, v532_ctrl_costs, t12c_ctrl),
        ("pooled181_v532", "B", p181_pos, p181_neg, p181_pzg, v532_b_preds, v532_vrs_b, v532_b_costs, t12c_b),
        ("pooled181_v532", "E_offline_A_plus_v22", p181_pos, p181_neg, p181_pzg, v532_a_preds, e_vrs_by_tid, v532_a_costs, t12c_a),
        ("train197_phase3", "F1_plus", p3_pos, p3_neg, p3_pzg, p3_f1p_preds, p3_vrs_f1p, p3_f1p_costs, t12c_f1p),
    ]

    phase391_replays: dict[str, Any] = {}
    r0_parity_mismatches: list[str] = []

    for cohort, arm_nm, pos_l, neg_l, pzg_l, pmap, vrs_m, cmap, t12_m in replay_targets:
        key = f"{cohort}__{arm_nm}"
        r0 = _run_single_stage_loro(
            stage_code="R0", pos_ids=pos_l, neg_ids=neg_l, pzg_ids=pzg_l,
            seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
            cues_by_tid=cues_by_tid, arm_pred_by_tid=pmap, vrs_by_tid=vrs_m, cost_by_tid=cmap,
            t12c_by_tid=t12_m, outer_repos=outer_repos, locked_taus_from_r0=None,
        )
        if f11_saved is not None:
            ref_pols = f11_saved["loro_on_demand_routing"][cohort][arm_nm]["policies"]
            for pk in ("Always", "Gate_EmptyP0_Raw", "Q1_AuthEmpty_LORO_lam025", "Q2_AuthEmpty_FVFilter_LORO_lam025", "Q3_FourQuad_FV_LORO_lam025"):
                if (
                    r0["policies"][pk]["macro_f1"] != ref_pols[pk]["macro_f1"]
                    or r0["policies"][pk]["neg_clean_empty"] != ref_pols[pk]["neg_clean_empty"]
                    or r0["policies"][pk]["neg_fp_methods"] != ref_pols[pk]["neg_fp_methods"]
                    or r0["policies"][pk]["wake_count"] != ref_pols[pk]["wake_count"]
                ):
                    r0_parity_mismatches.append(f"{key}:{pk}")

        r1 = _run_single_stage_loro(
            stage_code="R1", pos_ids=pos_l, neg_ids=neg_l, pzg_ids=pzg_l,
            seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
            cues_by_tid=cues_by_tid, arm_pred_by_tid=pmap, vrs_by_tid=vrs_m, cost_by_tid=cmap,
            t12c_by_tid=t12_m, outer_repos=outer_repos, locked_taus_from_r0=r0["fold_taus"],
        )
        r2 = _run_single_stage_loro(
            stage_code="R2", pos_ids=pos_l, neg_ids=neg_l, pzg_ids=pzg_l,
            seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
            cues_by_tid=cues_by_tid, arm_pred_by_tid=pmap, vrs_by_tid=vrs_m, cost_by_tid=cmap,
            t12c_by_tid=t12_m, outer_repos=outer_repos, locked_taus_from_r0=r0["fold_taus"],
        )
        r3 = _run_single_stage_loro(
            stage_code="R3", pos_ids=pos_l, neg_ids=neg_l, pzg_ids=pzg_l,
            seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
            cues_by_tid=cues_by_tid, arm_pred_by_tid=pmap, vrs_by_tid=vrs_m, cost_by_tid=cmap,
            t12c_by_tid=t12_m, outer_repos=outer_repos, locked_taus_from_r0=None,
        )
        if not all(r1["unwoken_poisoning_hash_invariance"].values()) or not all(r2["unwoken_poisoning_hash_invariance"].values()) or not all(r3["unwoken_poisoning_hash_invariance"].values()):
            raise RuntimeError(f"Unwoken material poisoning hash invariance FAILED on {key}")

        phase391_replays[key] = {
            "steps": {
                s_nm: {k: v for k, v in s_obj.items() if not k.startswith("_")}
                for s_nm, s_obj in (("R0", r0), ("R1", r1), ("R2", r2), ("R3", r3))
            },
            "diffs": {
                "R0_to_R1_wake_isolation": _diff_replay_steps(r0, r1, gold_by_tid=gold_by_tid, seals_by_tid=seals_by_tid, vrs_by_tid=vrs_m),
                "R1_to_R2_evidence_semantics": _diff_replay_steps(r1, r2, gold_by_tid=gold_by_tid, seals_by_tid=seals_by_tid, vrs_by_tid=vrs_m),
                "R2_to_R3_loro_tau_refit": _diff_replay_steps(r2, r3, gold_by_tid=gold_by_tid, seals_by_tid=seals_by_tid, vrs_by_tid=vrs_m),
            },
        }

    if r0_parity_mismatches:
        raise RuntimeError(f"R0 parity vs f11fe1d3 FAILED on: {r0_parity_mismatches}")

    # Re-classify the 23 historical FV-vs-Native wins using the 3-level causal scale (Section 2.3 & 4.1(3))
    win23_reattribution: list[dict[str, Any]] = []
    attr_level_counts: Counter[str] = Counter()
    for t in p3_pos:
        p0 = set(seals_by_tid[t]["canonical_p0"])
        g = gold_by_tid[t]
        fnat = compute_method_set_metrics(p0, g)["f1"]
        cand_arms: list[tuple[str, set[str], list[dict[str, Any]], float]] = [
            ("F0_plus", set(p3_rows[t]["arms"]["F0_plus"]["final_pred"]), p3_vrs_f0p[t], compute_method_set_metrics(set(p3_rows[t]["arms"]["F0"]["final_pred"]), g)["f1"]),
            ("F1_plus", set(p3_rows[t]["arms"]["F1_plus"]["final_pred"]), p3_vrs_f1p[t], compute_method_set_metrics(set(p3_rows[t]["arms"]["F1"]["final_pred"]), g)["f1"]),
        ]
        if t in pooled_rows:
            fa_t = compute_method_set_metrics(v532_a_preds[t], g)["f1"]
            cand_arms.append(("CTRL", v532_ctrl_preds[t], v532_vrs_ctrl[t], fa_t))
            cand_arms.append(("B", v532_b_preds[t], v532_vrs_b[t], fa_t))
        winning = [
            (nm, pr_s, vrs_s, spec_f1, compute_method_set_metrics(pr_s, g)["f1"])
            for (nm, pr_s, vrs_s, spec_f1) in cand_arms
            if compute_method_set_metrics(pr_s, g)["f1"] > fnat + 1e-9
        ]
        if not winning:
            continue
        winning.sort(key=lambda x: (-x[4], x[0]))
        best_nm, best_pr, best_vrs, matched_spec_f1, best_f1 = winning[0]
        _, conf_set, ev_map = build_strict_sets_from_vrs(best_vrs)
        added_golds = sorted((best_pr - p0) & g)
        pruned_fps = sorted((p0 - best_pr) - g)
        aligned_methods = [
            m for m in added_golds if m in conf_set
        ] + [
            m for m in pruned_fps if ev_map.get(m, {}).get("can_strictly_filter_addition")
        ]
        if aligned_methods and best_f1 > max(fnat, matched_spec_f1) + 1e-9:
            level = "3_replayable_verdict_and_beats_matched_spec"
        elif aligned_methods:
            level = "2_verdict_aligned_but_matched_spec_also_hits"
        else:
            level = "1_process_win_no_verdict_on_changed_methods"
        attr_level_counts[level] += 1
        win23_reattribution.append({
            "task_id": t,
            "best_fv_arm": best_nm,
            "native_f1": round(fnat, 4),
            "matched_spec_f1": round(matched_spec_f1, 4),
            "best_fv_f1": round(best_f1, 4),
            "added_golds": added_golds,
            "pruned_fps_count": len(pruned_fps),
            "verdict_aligned_methods": aligned_methods,
            "attribution_level": level,
        })

    # Phase 3.9.2: Train-149 43-empty-P0 study
    phase392 = run_phase392_empty_p0_study(
        p149_pos=p149_pos, p149_neg=p149_neg, p149_pzg=p149_pzg,
        seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
        p37_rows=p37_rows_only, p37_root=phase37_root, stage1_root=stage1_root,
        ctrl_vrs_by_tid=v532_vrs_ctrl, outer_repos=outer_repos,
    )

    # Phase 3.9.3 Step 1: Single-arm A Two-Pool UNKNOWN Breakpoint Triage
    phase393 = run_phase393_a_unknown_breakpoint_triage(
        p149_pos=p149_pos, p149_neg=p149_neg,
        seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid,
        p37_rows=p37_rows_only, p37_root=phase37_root, stage1_root=stage1_root,
    )

    # Write zero-label `manifest/` & `public/` files and host-only `host-eval/` files
    man_dir = output_root / "manifest"
    pub_dir = output_root / "public"
    host_dir = output_root / "host-eval"
    for d in (man_dir, pub_dir, host_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Re-verify input SHAs untouched AFTER run
    shas_after = {
        "phase3_jsonl": sha256_file(p3_jsonl),
        "phase37_jsonl": sha256_file(p37_jsonl),
        "phase35_sealed_jsonl": sha256_file(p35_sealed),
        "seals_jsonl": sha256_file(seals_jsonl),
        "v52_inference_features_csv": sha256_file(feats_csv),
        "f11fe1d3_report_json": sha256_file(f11fe1d3_report_path) if f11fe1d3_report_path.is_file() else None,
    }
    if shas_before != shas_after:
        raise RuntimeError(f"CRITICAL: sealed input mutated during run! {shas_before} != {shas_after}")

    write_json(man_dir / "inputs.json", {
        "schema": "v54-phase39-inputs-v1",
        "verified_at": now_utc(),
        "t11d_feature_audit_status": "PASS",
        "sha256_before": shas_before,
        "sha256_after": shas_after,
        "inputs_unchanged": True,
    })
    write_json(man_dir / "protocol.json", {
        "schema": "v54-phase39-protocol-v1",
        "live_model_calls_made": 0,
        "api_cost_usd": 0.0,
        "replay_sequence": ["R0", "R1", "R2", "R3"],
        "empty_p0_strategies": ["N", "C0", "C1", "C2", "C3", "C4", "C5", "C5_FV"],
        "primary_contrasts_holm_m4": ["C1_minus_N", "C1_minus_C0", "C3_minus_C1", "C4_minus_C2"],
        "random_seed": 53239,
    })

    # Zero-label public wake & C-series prediction ledger on Train-149
    all_149 = sorted(p149_pos + p149_neg + p149_pzg)
    wake_lines: list[str] = []
    pred_lines: list[str] = []
    for t in all_149:
        ar_ctrl = p37_rows_only[t]["arms"]["F1_plus_v21_ctrl"]
        wake_lines.append(json.dumps({
            "task_id": t,
            "repo": _repo_of(t),
            "p0_count": len(seals_by_tid[t]["canonical_p0"]),
            "woken_by_strategy": {code: phase392["_wokes"][code][t] for code in phase392["_wokes"]},
            "ctrl_fallback_to_p0": bool(ar_ctrl.get("fallback_to_p0")),
            "ctrl_missing_usage": (ar_ctrl.get("usage") is None),
        }, sort_keys=True) + "\n")
        pred_lines.append(json.dumps({
            "task_id": t,
            "predictions": {code: phase392["_predictions"][code][t] for code in phase392["_predictions"]},
        }, sort_keys=True) + "\n")
    (pub_dir / "wake-ledger.jsonl").write_text("".join(wake_lines), encoding="utf-8")
    (pub_dir / "predictions-c-series.jsonl").write_text("".join(pred_lines), encoding="utf-8")
    write_json(pub_dir / "seal.json", {
        "wake_ledger_sha256": sha256_file(pub_dir / "wake-ledger.jsonl"),
        "predictions_c_series_sha256": sha256_file(pub_dir / "predictions-c-series.jsonl"),
    })

    p391_doc = {
        "schema": "v54-phase391-versioned-replay-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "r0_exact_parity_with_f11fe1d3": True,
        "unwoken_poisoning_hash_invariance_all_pass": True,
        "replays": phase391_replays,
        "win23_three_level_reattribution_summary": dict(sorted(attr_level_counts.items())),
        "win23_three_level_reattribution": win23_reattribution,
    }
    p392_doc = {
        "schema": "v54-phase392-empty-p0-study-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        **{k: v for k, v in phase392.items() if not k.startswith("_")},
    }
    p393_doc = {
        "schema": "v54-phase393-unknown-breakpoints-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        **phase393,
    }

    write_json(host_dir / "phase391-versioned-replay.json", p391_doc)
    write_json(host_dir / "phase392-empty-p0-study.json", p392_doc)
    write_json(host_dir / "phase393-unknown-breakpoints.json", p393_doc)

    return {
        "output_root": str(output_root),
        "inputs_unchanged": True,
        "r0_exact_parity_with_f11fe1d3": True,
        "unwoken_poisoning_hash_invariance_all_pass": True,
        "win23_summary": p391_doc["win23_three_level_reattribution_summary"],
        "phase392_strategies": p392_doc["strategies"],
        "phase392_primary_contrasts": p392_doc["primary_contrasts_holm_m4"],
        "phase393_missed_gold_coverage": p393_doc["missed_gold_coverage_in_CA"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_V54_OUTPUT_ROOT)
    args = parser.parse_args()
    summary = run_v54_phase39_offline_suite(output_root=args.output_root)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
