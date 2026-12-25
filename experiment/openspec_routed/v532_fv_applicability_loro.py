"""v5.3.2 Offline FV Applicability Domain Profiler & 7-Repo LORO On-Demand Routing Evaluator.

Strictly read-only & zero live model calls (`live_model_calls_made == 0`).
1. Profiles across ALL sealed cohorts (`train197_phase3`, `train149_phase37`, `pooled181_v532`)
   where Formal Verification (FV) outperforms `Native` and matched `Spec-Only` arms:
   - Multi-dimensional stratification (`Native P0` failure strata, `|P0|` cardinality,
     `route1_completeness x route2_infer_primary`, public contract lexical cues, `V0..V4` tiers).
   - Method-level verdict reliability matrix (`in_p0` vs `non_p0` candidate additions) across
     `F0_plus`, `F1_plus`, `CTRL`, `B`, and the offline `E_offline` prototype (`A` + post-hoc
     `public_v532` `v2.2` modeler & `public_v532_verify` verifier on `A`'s saved contracts).
   - Forensic catalog of all FV-beats-Native positive PRs & strict-FV wins (`FV > max(Native, Spec)`).
2. Evaluates zero-leakage, inference-visible on-demand triggered FV routing policies under strict
   7-Repo Leave-One-Repo-Out (LORO) out-of-fold calibration:
   - Never reads `gold_testcases`, `dataset`, or `exact_match_p0` inside any policy decision.
   - Isolates positive-partition zero-target tasks (`scrapy__scrapy__pr8067`) from both `pos` and `neg`.
   - Reports Macro/Micro F1, 95% bootstrap CI, Holm-adjusted p-values, neg specificity/FP counts,
     exact-`P0` protection, `EmptyRescue`, `AddPrecision`, wake rate, and recorded USD savings.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import sys
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, write_json
from .v52_loro_eval import OUTER_REPOS_DEFAULT
from .v52_selective_policy import empty_draft_authenticity_score
from .v52_state_features import (
    DEFAULT_OUTPUT_DIR as DEFAULT_PHASE0_DIR,
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SOURCE_INDEX_CACHE,
    load_cached_source_index_payload,
)
from .v53_factorial_scoring import (
    classify_native_p0_failure_strata,
    compute_method_set_metrics,
    holm_bonferroni_adjust,
    macro_contrast_significance,
)
from .v532_stage2_scoring import (
    ZERO_TARGET_POSITIVE_TASK_IDS,
    _cost_from_usage,
    _micro_bootstrap_contrast,
    _micro_f1,
    _safe_ratio,
)

BATCH_DIR = BENCH / "batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from public_static_evidence import extract_task_clues, verify_candidate_additions  # type: ignore
from public_v532 import model_tests_for_profile  # type: ignore
from public_v532_verify import run_machine_verification_for_profile  # type: ignore

DEFAULT_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1/deepseek-flash")
DEFAULT_HOST_LABELS = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json")
DEFAULT_PHASE3_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v53-phase3-train197-ds-370k-20261223-v1")
DEFAULT_PHASE21_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v53-phase21-pilot16-ds-370k-20261223-v1")
DEFAULT_PHASE35_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v532-phase35-pilot32-ds-120k-20261223-v1")
DEFAULT_PHASE37_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v532-phase37-train149-ds-120k-20261224-v1")
DEFAULT_OUTPUT_DIR = Path("/data2/wangzuohit/NLPU-experiments/v532-fv-applicability-20261225-v1/host-eval")

TAU_GRID: tuple[float, ...] = (-0.50, -0.25, 0.00, 0.15, 0.25, 0.40, 0.50, 0.75)

_VERDICT_RANK: dict[str, int] = {
    "PROVEN_CONFLICT": 5,
    "FINITE_SAMPLE_CONFLICT_WITNESS": 4,
    "WEAK_ASSERTION": 3,
    "IN_SCOPE_PRESERVED": 2,
    "DISJOINT_SCOPE": 1,
    "IN_SCOPE_UNKNOWN": 0,
    "UNKNOWN": 0,
}

_DEPRECATION_RE = re.compile(r"\bdeprecat\w*|\bremov(?:e[sd]?|ing)\b.*\b(?:warning|deprecated|legacy|alias)\b", re.IGNORECASE)
_EXC_WARN_RE = re.compile(
    r"\b(?:raises?|raised|exception|valueerror|typeerror|keyerror|runtimeerror|attributeerror|"
    r"warning|warn|userwarning|deprecationwarning|futurewarning|error\s+message|error\s+when)\b",
    re.IGNORECASE,
)
_SIG_DEFAULT_RE = re.compile(
    r"\b(?:signature|default\s+value|default\s+argument|kwarg|keyword[- ]only|positional|"
    r"parameter|argument|return\s+tuple|overload|typing|check_untyped_defs|mypy)\b",
    re.IGNORECASE,
)
_NEW_FEAT_RE = re.compile(
    r"\b(?:add\s+support\s+for|adds?\s+new|introduce[sd]?|implement[sd]?|"
    r"new\s+(?:feature|function|method|class|option|parameter|module|hook|setting|api|command|filter))\b",
    re.IGNORECASE,
)


def _repo_of(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def _p0_bucket(p0_len: int) -> str:
    if p0_len == 0:
        return "0_empty"
    if p0_len == 1:
        return "1_single"
    if p0_len <= 4:
        return "2_to_4_small"
    return "5_plus_large"


def _extract_public_task_cues(task_md: str) -> dict[str, Any]:
    title = ""
    lines = [ln.strip() for ln in task_md.splitlines() if ln.strip()]
    for idx, ln in enumerate(lines):
        if ln.lower().startswith("## title") and idx + 1 < len(lines):
            title = lines[idx + 1][:100]
            break
    if not title and lines:
        title = lines[0][:100]
    dep = bool(_DEPRECATION_RE.search(task_md))
    exc_w = bool(_EXC_WARN_RE.search(task_md))
    sig = bool(_SIG_DEFAULT_RE.search(task_md))
    new_f = bool(_NEW_FEAT_RE.search(task_md))
    return {
        "title": title,
        "has_deprecation_cue": dep,
        "has_exception_or_warning_cue": exc_w,
        "has_signature_or_default_cue": sig,
        "has_new_feature_cue": new_f,
        "has_any_contract_cue": dep or exc_w or sig,
    }


def _classify_pair_verdict(pair_rec: dict[str, Any], *, semantics_mode: str = "v54_strict") -> str:
    cs = str(pair_rec.get("conflict_status") or "")
    ws = str(pair_rec.get("weak_assertion_status") or "")
    ss = str(pair_rec.get("scope_status") or "")
    imp = str(pair_rec.get("impact_state") or "")
    cps = str(pair_rec.get("caller_preserved_status") or "")
    if cs == "PROVEN_CONFLICT":
        return "PROVEN_CONFLICT"
    if cs == "FINITE_SAMPLE_CONFLICT_WITNESS":
        return "FINITE_SAMPLE_CONFLICT_WITNESS"
    if ws == "WEAK_ASSERTION":
        return "WEAK_ASSERTION"
    if ss == "DISJOINT_SCOPE":
        if semantics_mode == "f11fe1d3_legacy":
            return "DISJOINT_SCOPE"
        wit = pair_rec.get("witness") or {}
        has_resolved = int(wit.get("resolved_callsite_count", 1) or 0) > 0
        if imp == "EXISTING_INPUTS_PRESERVED" and has_resolved:
            return "DISJOINT_SCOPE"
        return "UNKNOWN"
    if ss == "IN_SCOPE":
        if semantics_mode == "f11fe1d3_legacy":
            return "IN_SCOPE_PRESERVED"
        if (
            imp == "EXISTING_INPUTS_PRESERVED"
            and cs == "NO_DIRECT_CONFLICT"
            and ws == "REJECTS_BAD"
            and cps == "ASSERTION_ALREADY_HANDLES_NEW_BEHAVIOR"
        ):
            return "IN_SCOPE_PRESERVED"
        return "IN_SCOPE_UNKNOWN"
    return "UNKNOWN"


def aggregate_verdict_map_from_reports(
    vr_docs: list[dict[str, Any]],
    *,
    semantics_mode: str = "v54_strict",
    latest_report_only: bool | None = None,
) -> dict[str, str]:
    """Return verdict tag per canonical `test_id` from non-truncated verification reports.

    Under `v54_strict` (default), binds strictly to the single latest valid verification report
    (`latest_report_only=True`) and distinguishes `IN_SCOPE_UNKNOWN` from proved `IN_SCOPE_PRESERVED`.
    """
    use_latest = (semantics_mode != "f11fe1d3_legacy") if latest_report_only is None else latest_report_only
    docs = (vr_docs[-1:] if (use_latest and vr_docs) else vr_docs)
    best: dict[str, str] = {}
    for doc in docs:
        for pr in (doc.get("pair_results") or []):
            if not isinstance(pr, dict):
                continue
            tid = str(pr.get("test_id") or "").strip()
            if not tid:
                continue
            tag = _classify_pair_verdict(pr, semantics_mode=semantics_mode)
            if tid not in best or _VERDICT_RANK[tag] > _VERDICT_RANK[best[tid]]:
                best[tid] = tag
    return best


def v_tier_from_verdict_map(vmap: dict[str, str]) -> str:
    if not vmap:
        return "V0"
    mx = max(_VERDICT_RANK.get(v, 0) for v in vmap.values())
    if mx >= 5:
        return "V3"
    if mx == 4:
        return "V2"
    if mx == 3:
        return "V4"
    if mx >= 1:
        return "V1"
    return "V0"


def _v_tier_strict_from_reports(vr_docs: list[dict[str, Any]]) -> str:
    """Match scoring convention: `V4` (weak) > `V3` (proven conflict) > `V2` (finite conflict) > `V1` (scope) > `V0`."""
    all_pairs = [
        pr
        for doc in vr_docs
        for pr in (doc.get("pair_results") or [])
        if isinstance(pr, dict)
    ]
    if any(p.get("weak_assertion_status") == "WEAK_ASSERTION" for p in all_pairs):
        return "V4"
    if any(p.get("conflict_status") == "PROVEN_CONFLICT" for p in all_pairs):
        return "V3"
    if any(p.get("conflict_status") == "FINITE_SAMPLE_CONFLICT_WITNESS" for p in all_pairs):
        return "V2"
    if any(p.get("scope_status") in {"IN_SCOPE", "DISJOINT_SCOPE"} for p in all_pairs):
        return "V1"
    return "V0"


def _load_non_truncated_vrs(roots: list[Path], task_id: str, arm: str) -> list[dict[str, Any]]:
    for rt in roots:
        sd = rt / "execution/runs" / task_id / arm / "scratch"
        if sd.is_dir():
            out: list[dict[str, Any]] = []
            for jf in sorted(sd.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name)):
                try:
                    d = json.loads(jf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(d, dict) and not d.get("truncated_stdout") and isinstance(d.get("pair_results"), list):
                    out.append(d)
            return out
    return []


def load_latest_validated_contract(scratch_dir: Path) -> dict[str, Any] | None:
    """Load the latest non-truncated validated local contract JSON from `scratch_dir`.

    Explicitly rejects `obligation_matrix.json` (whose `clauses` field is a list of strings)
    and any `truncated_stdout: true` wrapper.
    """
    if not scratch_dir.is_dir():
        return None
    latest: dict[str, Any] | None = None
    for jf in sorted(scratch_dir.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name)):
        try:
            d = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("truncated_stdout") is True:
            continue
        schema = str(d.get("schema") or "")
        norm_clauses = d.get("normalized_clauses")
        is_contract = schema.startswith("v53-local-contract-") or (
            isinstance(norm_clauses, list) and all(isinstance(c, dict) for c in norm_clauses)
        )
        if is_contract:
            latest = d
    return latest


def _resolve_stage1_task_dir(stage1_root: Path, task_id: str) -> Path | None:
    for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
        cand = stage1_root / sub / "tasks" / task_id
        if cand.is_dir():
            return cand
    return None


def _compute_verdict_reliability_matrix(
    *,
    task_ids: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    verdict_maps_by_tid: dict[str, dict[str, str]],
    candidate_filter_by_tid: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    in_p0 = Counter()
    not_p0 = Counter()
    non_p0_examples: list[dict[str, Any]] = []
    for tid in task_ids:
        p0 = set(seals_by_tid[tid]["canonical_p0"])
        gold = gold_by_tid.get(tid, set())
        vmap = verdict_maps_by_tid.get(tid) or {}
        if candidate_filter_by_tid is not None:
            eval_ids = sorted(candidate_filter_by_tid.get(tid) or set())
        else:
            eval_ids = sorted(vmap.keys())
        for m_id in eval_ids:
            tag = vmap.get(m_id, "UNKNOWN")
            is_g = m_id in gold
            if m_id in p0:
                in_p0[(tag, is_g)] += 1
            else:
                not_p0[(tag, is_g)] += 1
                if tag in {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS", "WEAK_ASSERTION"}:
                    non_p0_examples.append({"task_id": tid, "method": m_id, "verdict": tag, "is_gold": is_g})

    def _fmt(cnt: Counter) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for tag in (
            "PROVEN_CONFLICT",
            "FINITE_SAMPLE_CONFLICT_WITNESS",
            "WEAK_ASSERTION",
            "IN_SCOPE_PRESERVED",
            "DISJOINT_SCOPE",
            "IN_SCOPE_UNKNOWN",
            "UNKNOWN",
        ):
            g_c = cnt[(tag, True)]
            fp_c = cnt[(tag, False)]
            tot = g_c + fp_c
            out[tag] = {"gold": g_c, "non_gold": fp_c, "total": tot, "gold_rate": _safe_ratio(g_c, tot)}
        return out

    return {
        "in_p0_methods": _fmt(in_p0),
        "non_p0_candidate_methods": _fmt(not_p0),
        "non_p0_v24_examples": non_p0_examples[:25],
    }


def decide_task_wake(
    *,
    policy_name: str,
    canonical_p0: set[str],
    inf_feat: dict[str, Any],
    task_cues: dict[str, Any],
    tau_empty: float,
) -> dict[str, Any]:
    """Stage-1->Stage-2 trigger decision interface: CANNOT observe Stage-2 predictions or verdicts."""
    p0_len = len(canonical_p0)
    if policy_name == "P0_Native":
        return {"should_wake": False, "branch": "lock_native", "auth_score": None, "tau_empty": None}
    if policy_name == "Always":
        return {"should_wake": True, "branch": "wake_all", "auth_score": None, "tau_empty": None}
    if policy_name == "Gate_EmptyP0_Raw":
        return {
            "should_wake": (p0_len == 0),
            "branch": "empty_p0" if p0_len == 0 else "lock_nonempty_p0",
            "auth_score": None,
            "tau_empty": None,
        }
    auth = round(empty_draft_authenticity_score(inf_feat), 6)
    if policy_name in {"Q1_AuthEmpty_TriggerOnly", "Q2_AuthEmpty_Plus_VerdictFilter"}:
        woke = (p0_len == 0 and auth >= tau_empty)
        return {
            "should_wake": woke,
            "branch": "auth_empty_wake" if woke else ("auth_empty_blocked" if p0_len == 0 else "lock_nonempty_p0"),
            "auth_score": auth if p0_len == 0 else None,
            "tau_empty": tau_empty if p0_len == 0 else None,
        }
    if policy_name in {"Q3_FourQuadrant_OnDemand_FV", "Q4_FourQuadrant_OnDemand_FV_Plus_BulkGuard"}:
        if p0_len == 0:
            woke = (auth >= tau_empty)
            return {
                "should_wake": woke,
                "branch": "quad_A_empty_wake" if woke else "quad_A_empty_blocked",
                "auth_score": auth,
                "tau_empty": tau_empty,
            }
        woke_c = bool(task_cues.get("has_any_contract_cue"))
        return {
            "should_wake": woke_c,
            "branch": "quad_C_contract_cue_wake" if woke_c else "quad_D_lock_nonempty_p0",
            "auth_score": None,
            "tau_empty": None,
        }
    raise ValueError(f"Unknown policy_name: {policy_name!r}")


def consume_woken_stage2(
    *,
    policy_name: str,
    canonical_p0: set[str],
    arm_pred: set[str],
    verdict_map: dict[str, str],
    t12c_verified_adds: set[str] | None,
    semantics_mode: str = "v54_strict",
    strict_veto_set: set[str] | None = None,
) -> set[str]:
    """Consume Stage-2 outputs ONLY for tasks already authorized by `decide_task_wake`."""
    p0_len = len(canonical_p0)
    if policy_name in {"Always", "Gate_EmptyP0_Raw", "Q1_AuthEmpty_TriggerOnly"}:
        return set(arm_pred)

    if semantics_mode == "f11fe1d3_legacy":
        non_conflict_reject = {"IN_SCOPE_PRESERVED", "DISJOINT_SCOPE", "WEAK_ASSERTION"}
    else:
        # v5.4 strict: WEAK_ASSERTION is pending extension review (never auto-vetoes); IN_SCOPE_UNKNOWN is never rejected
        non_conflict_reject = {"IN_SCOPE_PRESERVED", "DISJOINT_SCOPE"}
    conflict_accept = {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"}

    def _should_filter_empty_add(m: str) -> bool:
        if strict_veto_set is not None:
            return m in strict_veto_set
        return verdict_map.get(m, "UNKNOWN") in non_conflict_reject

    if policy_name == "Q2_AuthEmpty_Plus_VerdictFilter":
        if p0_len == 0:
            return {m for m in arm_pred if not _should_filter_empty_add(m)}
        return set(canonical_p0)

    if policy_name in {"Q3_FourQuadrant_OnDemand_FV", "Q4_FourQuadrant_OnDemand_FV_Plus_BulkGuard"}:
        if p0_len == 0:
            kept = {m for m in arm_pred if not _should_filter_empty_add(m)}
            if policy_name == "Q4_FourQuadrant_OnDemand_FV_Plus_BulkGuard":
                unknown_adds = {m for m in kept if verdict_map.get(m, "UNKNOWN") in {"UNKNOWN", "IN_SCOPE_UNKNOWN"}}
                if len(unknown_adds) >= 3 and t12c_verified_adds is not None:
                    conflict_adds = kept - unknown_adds
                    kept = conflict_adds | (unknown_adds & t12c_verified_adds)
            return kept
        conflict_adds = {m for m in (arm_pred - canonical_p0) if verdict_map.get(m) in conflict_accept}
        return canonical_p0 | conflict_adds

    raise ValueError(f"Unknown policy_name: {policy_name!r}")


def _apply_policy_to_task(
    *,
    policy_name: str,
    canonical_p0: set[str],
    inf_feat: dict[str, Any],
    task_cues: dict[str, Any],
    arm_pred: set[str] | None,
    verdict_map: dict[str, str] | None,
    tau_empty: float,
    t12c_verified_adds: set[str] | None,
    semantics_mode: str = "v54_strict",
    enforce_wake_isolation: bool = True,
    strict_veto_set: set[str] | None = None,
) -> tuple[set[str], bool, bool]:
    """Pure zero-leakage inference-time policy returning `(pred_set, woke_stage2, effective_edit)`.

    Under default `enforce_wake_isolation=True`, unwoken tasks immediately return `canonical_p0`
    without reading `arm_pred` or `verdict_map`.
    """
    wake = decide_task_wake(
        policy_name=policy_name,
        canonical_p0=canonical_p0,
        inf_feat=inf_feat,
        task_cues=task_cues,
        tau_empty=tau_empty,
    )
    if not wake["should_wake"]:
        is_f11_q3_nonempty_leak = (
            not enforce_wake_isolation
            and len(canonical_p0) > 0
            and policy_name in {"Q3_FourQuadrant_OnDemand_FV", "Q4_FourQuadrant_OnDemand_FV_Plus_BulkGuard"}
        )
        if not is_f11_q3_nonempty_leak:
            return set(canonical_p0), False, False
    out = consume_woken_stage2(
        policy_name=policy_name,
        canonical_p0=canonical_p0,
        arm_pred=arm_pred or set(),
        verdict_map=verdict_map or {},
        t12c_verified_adds=t12c_verified_adds,
        semantics_mode=semantics_mode,
        strict_veto_set=strict_veto_set,
    )
    return out, bool(wake["should_wake"]), (out != canonical_p0)


def _fit_tau_on_train_fold(
    *,
    policy_name: str,
    train_pos_ids: list[str],
    train_neg_ids: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    feats_by_tid: dict[str, dict[str, Any]],
    cues_by_tid: dict[str, dict[str, Any]],
    arm_pred_by_tid: dict[str, set[str]],
    vmap_by_tid: dict[str, dict[str, str]],
    t12c_by_tid: dict[str, set[str] | None],
    lambda_neg: float,
) -> float:
    n_p = len(train_pos_ids)
    n_n = max(1, len(train_neg_ids))
    neg_weight = lambda_neg * (n_p / n_n)
    best_tau = 0.25
    best_util = -1e18
    for tau in TAU_GRID:
        pos_gain = 0.0
        for t in train_pos_ids:
            p0 = set(seals_by_tid[t]["canonical_p0"])
            g = gold_by_tid[t]
            pred, _, _ = _apply_policy_to_task(
                policy_name=policy_name,
                canonical_p0=p0,
                inf_feat=feats_by_tid[t],
                task_cues=cues_by_tid[t],
                arm_pred=arm_pred_by_tid[t],
                verdict_map=vmap_by_tid.get(t) or {},
                tau_empty=tau,
                t12c_verified_adds=t12c_by_tid.get(t),
            )
            pos_gain += compute_method_set_metrics(pred, g)["f1"] - compute_method_set_metrics(p0, g)["f1"]
        neg_penalty = 0.0
        for t in train_neg_ids:
            p0 = set(seals_by_tid[t]["canonical_p0"])
            pred, _, _ = _apply_policy_to_task(
                policy_name=policy_name,
                canonical_p0=p0,
                inf_feat=feats_by_tid[t],
                task_cues=cues_by_tid[t],
                arm_pred=arm_pred_by_tid[t],
                verdict_map=vmap_by_tid.get(t) or {},
                tau_empty=tau,
                t12c_verified_adds=t12c_by_tid.get(t),
            )
            neg_penalty += (1.0 if pred else 0.0) - (1.0 if p0 else 0.0)
        util = pos_gain - neg_weight * neg_penalty
        # Tie-break toward higher (more conservative) threshold
        if util > best_util + 1e-12 or (abs(util - best_util) <= 1e-12 and tau > best_tau):
            best_util = util
            best_tau = tau
    return best_tau


def _evaluate_policy_predictions(
    *,
    pos_ids: list[str],
    neg_ids: list[str],
    pzg_ids: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    preds_by_tid: dict[str, set[str]],
    woke_by_tid: dict[str, bool],
    edited_by_tid: dict[str, bool],
    cost_by_tid: dict[str, float | None],
) -> dict[str, Any]:
    tp_tot = fp_tot = fn_tot = 0
    f1s: list[float] = []
    precs: list[float] = []
    recs: list[float] = []
    add_tp = add_fp = 0
    exact_tot = exact_prot = 0
    emp_tot = emp_hits = 0
    per_pos_f1: dict[str, float] = {}
    per_pos_cnt: dict[str, dict[str, int]] = {}

    for t in pos_ids:
        p0 = set(seals_by_tid[t]["canonical_p0"])
        g = gold_by_tid[t]
        pr = preds_by_tid[t]
        m = compute_method_set_metrics(pr, g)
        per_pos_f1[t] = m["f1"]
        per_pos_cnt[t] = {"tp": m["tp"], "fp": m["fp"], "fn": m["fn"]}
        tp_tot += m["tp"]
        fp_tot += m["fp"]
        fn_tot += m["fn"]
        f1s.append(m["f1"])
        precs.append(m["precision"])
        recs.append(m["recall"])
        added = pr - p0
        add_tp += len(added & g)
        add_fp += len(added - g)
        if p0 == g:
            exact_tot += 1
            if pr == g:
                exact_prot += 1
        if not p0:
            emp_tot += 1
            if pr & g:
                emp_hits += 1

    neg_clean = 0
    neg_fp_methods = 0
    neg_added_fp = 0
    neg_max_fp = 0
    for t in neg_ids:
        p0 = set(seals_by_tid[t]["canonical_p0"])
        pr = preds_by_tid[t]
        if not pr:
            neg_clean += 1
        else:
            neg_fp_methods += len(pr)
            neg_added_fp += len(pr - p0)
            neg_max_fp = max(neg_max_fp, len(pr))

    pzg_fp_methods = sum(len(preds_by_tid[t]) for t in pzg_ids)
    all_ids = pos_ids + neg_ids + pzg_ids
    n_all = len(all_ids)
    n_woke = sum(1 for t in all_ids if woke_by_tid[t])
    n_edited = sum(1 for t in all_ids if edited_by_tid[t])
    full_cost = sum(c for t in all_ids if (c := cost_by_tid.get(t)) is not None)
    woke_cost = sum(c for t in all_ids if woke_by_tid[t] and (c := cost_by_tid.get(t)) is not None)
    miss_u_woke = sum(1 for t in all_ids if woke_by_tid[t] and cost_by_tid.get(t) is None)

    return {
        "n_pos": len(pos_ids),
        "n_neg": len(neg_ids),
        "n_pos_zero_gold": len(pzg_ids),
        "macro_f1": round(sum(f1s) / len(f1s), 6) if f1s else 0.0,
        "macro_precision": round(sum(precs) / len(precs), 6) if precs else 0.0,
        "macro_recall": round(sum(recs) / len(recs), 6) if recs else 0.0,
        "micro_f1": round(_micro_f1(tp_tot, fp_tot, fn_tot), 6),
        "tp": tp_tot,
        "fp": fp_tot,
        "fn": fn_tot,
        "neg_clean_empty": neg_clean,
        "neg_specificity": round(neg_clean / len(neg_ids), 6) if neg_ids else 0.0,
        "neg_fp_methods": neg_fp_methods,
        "neg_added_fp_methods": neg_added_fp,
        "neg_max_fp_single_task": neg_max_fp,
        "pos_zero_gold_fp_methods": pzg_fp_methods,
        "exact_p0_protected": exact_prot,
        "exact_p0_total": exact_tot,
        "exact_p0_protection_rate": _safe_ratio(exact_prot, exact_tot),
        "empty_p0_hits": emp_hits,
        "empty_p0_total": emp_tot,
        "empty_p0_rescue_rate": _safe_ratio(emp_hits, emp_tot),
        "add_tp": add_tp,
        "add_fp": add_fp,
        "pos_add_precision": _safe_ratio(add_tp, add_tp + add_fp),
        "all_tasks_add_precision": _safe_ratio(add_tp, add_tp + add_fp + neg_added_fp),
        "wake_count": n_woke,
        "wake_rate": _safe_ratio(n_woke, n_all),
        "effective_edit_count": n_edited,
        "effective_edit_rate": _safe_ratio(n_edited, n_all),
        "woke_recorded_cost_usd": round(woke_cost, 6),
        "full_arm_recorded_cost_usd": round(full_cost, 6),
        "cost_savings_pct": round(100.0 * (1.0 - woke_cost / full_cost), 2) if full_cost > 0 else 0.0,
        "woke_missing_usage_count": miss_u_woke,
        "_per_pos_f1": per_pos_f1,
        "_per_pos_cnt": per_pos_cnt,
    }


def run_loro_evaluation_for_arm(
    *,
    arm_label: str,
    pos_ids: list[str],
    neg_ids: list[str],
    pzg_ids: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    feats_by_tid: dict[str, dict[str, Any]],
    cues_by_tid: dict[str, dict[str, Any]],
    arm_pred_by_tid: dict[str, set[str]],
    vmap_by_tid: dict[str, dict[str, str]],
    cost_by_tid: dict[str, float | None],
    t12c_by_tid: dict[str, set[str] | None],
    outer_repos: list[str],
    n_iter: int = 5000,
) -> dict[str, Any]:
    """Run strict out-of-fold 7-Repo LORO evaluation for all policies on one arm."""
    all_ids = pos_ids + neg_ids + pzg_ids
    native_preds = {t: set(seals_by_tid[t]["canonical_p0"]) for t in all_ids}
    native_ev = _evaluate_policy_predictions(
        pos_ids=pos_ids, neg_ids=neg_ids, pzg_ids=pzg_ids,
        seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid,
        preds_by_tid=native_preds, woke_by_tid={t: False for t in all_ids},
        edited_by_tid={t: False for t in all_ids}, cost_by_tid=cost_by_tid,
    )

    policy_specs: list[tuple[str, str, float | None]] = [
        ("Always", "Always", None),
        ("Gate_EmptyP0_Raw", "Gate_EmptyP0_Raw", None),
        ("Q1_AuthEmpty_Fixed025", "Q1_AuthEmpty_TriggerOnly", 0.25),
        ("Q1_AuthEmpty_LORO_lam025", "Q1_AuthEmpty_TriggerOnly", -0.25),
        ("Q2_AuthEmpty_FVFilter_Fixed025", "Q2_AuthEmpty_Plus_VerdictFilter", 0.25),
        ("Q2_AuthEmpty_FVFilter_LORO_lam025", "Q2_AuthEmpty_Plus_VerdictFilter", -0.25),
        ("Q2_AuthEmpty_FVFilter_LORO_lam050", "Q2_AuthEmpty_Plus_VerdictFilter", -0.50),
        ("Q3_FourQuad_FV_Fixed025", "Q3_FourQuadrant_OnDemand_FV", 0.25),
        ("Q3_FourQuad_FV_LORO_lam025", "Q3_FourQuadrant_OnDemand_FV", -0.25),
        ("Q3_FourQuad_FV_LORO_lam050", "Q3_FourQuadrant_OnDemand_FV", -0.50),
        ("Q4_FourQuad_FV_BulkGuard_LORO_lam025", "Q4_FourQuadrant_OnDemand_FV_Plus_BulkGuard", -0.25),
    ]

    results: dict[str, Any] = {"arm_label": arm_label, "Native": {k: v for k, v in native_ev.items() if not k.startswith("_")}}
    eval_objs: dict[str, dict[str, Any]] = {"Native": native_ev}
    taus_log: dict[str, dict[str, float]] = {}

    for label, fn_name, mode in policy_specs:
        preds: dict[str, set[str]] = {}
        wokes: dict[str, bool] = {}
        edits: dict[str, bool] = {}
        if mode is None or mode >= 0:
            fixed_tau = 0.25 if mode is None else mode
            for t in all_ids:
                pr, wk, ed = _apply_policy_to_task(
                    policy_name=fn_name,
                    canonical_p0=set(seals_by_tid[t]["canonical_p0"]),
                    inf_feat=feats_by_tid[t],
                    task_cues=cues_by_tid[t],
                    arm_pred=arm_pred_by_tid[t],
                    verdict_map=vmap_by_tid.get(t) or {},
                    tau_empty=fixed_tau,
                    t12c_verified_adds=t12c_by_tid.get(t),
                )
                preds[t], wokes[t], edits[t] = pr, wk, ed
        else:
            lam = abs(mode)
            fold_taus: dict[str, float] = {}
            for holdout_repo in outer_repos:
                tr_pos = [t for t in pos_ids if _repo_of(t) != holdout_repo]
                tr_neg = [t for t in neg_ids if _repo_of(t) != holdout_repo]
                tau_f = _fit_tau_on_train_fold(
                    policy_name=fn_name,
                    train_pos_ids=tr_pos,
                    train_neg_ids=tr_neg,
                    seals_by_tid=seals_by_tid,
                    gold_by_tid=gold_by_tid,
                    feats_by_tid=feats_by_tid,
                    cues_by_tid=cues_by_tid,
                    arm_pred_by_tid=arm_pred_by_tid,
                    vmap_by_tid=vmap_by_tid,
                    t12c_by_tid=t12c_by_tid,
                    lambda_neg=lam,
                )
                fold_taus[holdout_repo] = tau_f
                for t in all_ids:
                    if _repo_of(t) == holdout_repo:
                        pr, wk, ed = _apply_policy_to_task(
                            policy_name=fn_name,
                            canonical_p0=set(seals_by_tid[t]["canonical_p0"]),
                            inf_feat=feats_by_tid[t],
                            task_cues=cues_by_tid[t],
                            arm_pred=arm_pred_by_tid[t],
                            verdict_map=vmap_by_tid.get(t) or {},
                            tau_empty=tau_f,
                            t12c_verified_adds=t12c_by_tid.get(t),
                        )
                        preds[t], wokes[t], edits[t] = pr, wk, ed
            # Safety fallback if any task repo outside outer_repos
            for t in all_ids:
                if t not in preds:
                    preds[t], wokes[t], edits[t] = set(seals_by_tid[t]["canonical_p0"]), False, False
            taus_log[label] = fold_taus

        ev = _evaluate_policy_predictions(
            pos_ids=pos_ids, neg_ids=neg_ids, pzg_ids=pzg_ids,
            seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid,
            preds_by_tid=preds, woke_by_tid=wokes, edited_by_tid=edits, cost_by_tid=cost_by_tid,
        )
        eval_objs[label] = ev
        results[label] = {k: v for k, v in ev.items() if not k.startswith("_")}

    # Paired contrasts (Holm-adjusted within vs_Native and vs_Always families)
    def _contrast(a_key: str, b_key: str) -> dict[str, Any]:
        diffs = [eval_objs[a_key]["_per_pos_f1"][t] - eval_objs[b_key]["_per_pos_f1"][t] for t in pos_ids]
        mc = macro_contrast_significance(diffs, task_ids=pos_ids, n_iter=n_iter)
        mrows = [
            {a_key: eval_objs[a_key]["_per_pos_cnt"][t], b_key: eval_objs[b_key]["_per_pos_cnt"][t]}
            for t in pos_ids
        ]
        mic = _micro_bootstrap_contrast(mrows, weights={a_key: 1.0, b_key: -1.0}, n_iter=min(n_iter, 4000))
        return {"macro_f1": mc, "micro_f1_reaggregated": mic}

    primary_policies = [
        "Always",
        "Gate_EmptyP0_Raw",
        "Q1_AuthEmpty_LORO_lam025",
        "Q2_AuthEmpty_FVFilter_LORO_lam025",
        "Q3_FourQuad_FV_LORO_lam025",
        "Q3_FourQuad_FV_LORO_lam050",
        "Q4_FourQuad_FV_BulkGuard_LORO_lam025",
    ]
    vs_native: dict[str, Any] = {}
    p_nat: dict[str, float] = {}
    for pk in primary_policies:
        c = _contrast(pk, "Native")
        vs_native[f"{pk}_minus_Native"] = c
        p_nat[f"{pk}_minus_Native"] = c["macro_f1"]["paired_sign_flip_p_two_sided"]
    for cid, ap in holm_bonferroni_adjust(p_nat).items():
        vs_native[cid]["macro_f1"]["p_holm"] = ap

    vs_always: dict[str, Any] = {}
    p_alw: dict[str, float] = {}
    for pk in primary_policies[1:]:
        c = _contrast(pk, "Always")
        vs_always[f"{pk}_minus_Always"] = c
        p_alw[f"{pk}_minus_Always"] = c["macro_f1"]["paired_sign_flip_p_two_sided"]
    for cid, ap in holm_bonferroni_adjust(p_alw).items():
        vs_always[cid]["macro_f1"]["p_holm"] = ap

    # Per-repo breakdown for key policy (`Q3_FourQuad_FV_LORO_lam025`) vs Native & Always
    by_repo: dict[str, Any] = {}
    for repo in outer_repos:
        r_pos = [t for t in pos_ids if _repo_of(t) == repo]
        if not r_pos:
            continue
        nat_r = sum(eval_objs["Native"]["_per_pos_f1"][t] for t in r_pos) / len(r_pos)
        alw_r = sum(eval_objs["Always"]["_per_pos_f1"][t] for t in r_pos) / len(r_pos)
        q2_r = sum(eval_objs["Q2_AuthEmpty_FVFilter_LORO_lam025"]["_per_pos_f1"][t] for t in r_pos) / len(r_pos)
        q3_r = sum(eval_objs["Q3_FourQuad_FV_LORO_lam025"]["_per_pos_f1"][t] for t in r_pos) / len(r_pos)
        by_repo[repo] = {
            "n_pos": len(r_pos),
            "Native": round(nat_r, 6),
            "Always": round(alw_r, 6),
            "Q2_LORO": round(q2_r, 6),
            "Q3_LORO": round(q3_r, 6),
            "Q3_minus_Native_pp": round(100.0 * (q3_r - nat_r), 2),
            "Q3_minus_Always_pp": round(100.0 * (q3_r - alw_r), 2),
        }

    return {
        "arm_label": arm_label,
        "policies": results,
        "contrasts_vs_native": vs_native,
        "contrasts_vs_always": vs_always,
        "loro_fold_taus": taus_log,
        "by_repo_pos_macro_f1": by_repo,
    }


def _stratify_cohort(
    *,
    pos_ids: list[str],
    seals_by_tid: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    feats_by_tid: dict[str, dict[str, Any]],
    cues_by_tid: dict[str, dict[str, Any]],
    arm_preds: dict[str, dict[str, set[str]]],
    v_tier_by_tid: dict[str, str],
) -> dict[str, Any]:
    def _agg(bucket_map: dict[str, list[str]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for bk, tids in sorted(bucket_map.items()):
            if not tids:
                continue
            row: dict[str, Any] = {"n_pos": len(tids)}
            nat_m = sum(compute_method_set_metrics(set(seals_by_tid[t]["canonical_p0"]), gold_by_tid[t])["f1"] for t in tids) / len(tids)
            row["Native"] = round(nat_m, 6)
            for anm, pmap in arm_preds.items():
                am = sum(compute_method_set_metrics(pmap[t], gold_by_tid[t])["f1"] for t in tids) / len(tids)
                row[anm] = round(am, 6)
                row[f"{anm}_minus_Native_pp"] = round(100.0 * (am - nat_m), 2)
            out[bk] = row
        return out

    by_failure: dict[str, list[str]] = defaultdict(list)
    by_p0_card: dict[str, list[str]] = defaultdict(list)
    by_r1: dict[str, list[str]] = defaultdict(list)
    by_r2: dict[str, list[str]] = defaultdict(list)
    by_cue: dict[str, list[str]] = defaultdict(list)
    by_vtier: dict[str, list[str]] = defaultdict(list)

    for t in pos_ids:
        p0 = set(seals_by_tid[t]["canonical_p0"])
        g = gold_by_tid[t]
        for st in classify_native_p0_failure_strata(p0_set=p0, gold_set=g, is_negative_partition=False, task_id=t):
            by_failure[st].append(t)
        by_p0_card[_p0_bucket(len(p0))].append(t)
        ft = feats_by_tid[t]
        by_r1[str(ft["route1_completeness"])].append(t)
        by_r2[str(ft["route2_infer_primary"])].append(t)
        cu = cues_by_tid[t]
        if cu["has_deprecation_cue"]:
            by_cue["deprecation_cue"].append(t)
        if cu["has_exception_or_warning_cue"]:
            by_cue["exception_or_warning_cue"].append(t)
        if cu["has_signature_or_default_cue"]:
            by_cue["signature_or_default_cue"].append(t)
        if cu["has_new_feature_cue"]:
            by_cue["new_feature_cue"].append(t)
        if not cu["has_any_contract_cue"]:
            by_cue["no_explicit_contract_cue"].append(t)
        vt = v_tier_by_tid.get(t, "V0")
        by_vtier[vt].append(t)
        if vt in {"V2", "V3", "V4"}:
            by_vtier["V2_to_V4_pooled"].append(t)
        if vt in {"V1", "V2", "V3", "V4"}:
            by_vtier["V1_to_V4_pooled"].append(t)

    return {
        "by_native_failure_strata": _agg(by_failure),
        "by_p0_cardinality": _agg(by_p0_card),
        "by_route1_completeness": _agg(by_r1),
        "by_route2_infer_primary": _agg(by_r2),
        "by_public_contract_cues": _agg(by_cue),
        "by_fv_evidence_tier": _agg(by_vtier),
    }


def _compute_t12c_bulk_verified_adds(
    *,
    task_ids: set[str],
    seals_by_tid: dict[str, dict[str, Any]],
    stage1_root: Path,
    arm_pred_by_tid: dict[str, set[str]],
    public_features_jsonl: Path,
    source_index_cache_dir: Path,
    prompt_manifest_jsonl: Path,
) -> dict[str, set[str] | None]:
    """Run existing zero-label `verify_candidate_additions` ONLY on empty-P0 tasks with `|adds| >= 3`."""
    need = {
        t
        for t in task_ids
        if not seals_by_tid[t]["canonical_p0"] and len(arm_pred_by_tid.get(t) or set()) >= 3
    }
    out: dict[str, set[str] | None] = {}
    if not need or not public_features_jsonl.is_file() or not prompt_manifest_jsonl.is_file():
        return out

    d_feats: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_by_tid: dict[str, str] = {}
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            o = json.loads(ln)
            if o.get("model_profile") == "deepseek-flash" and o.get("task_id") in need:
                d_feats[str(o["task_id"])][str(o["test_id"])] = o
                if o.get("tree_sha256"):
                    tree_by_tid[str(o["task_id"])] = str(o["tree_sha256"])

    man_by_tid: dict[str, dict[str, Any]] = {}
    with prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            o = json.loads(ln)
            if o.get("model") == "deepseek-flash" and o.get("task_id") in need and o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                man_by_tid[str(o["task_id"])] = o

    for t in sorted(need):
        tdir = _resolve_stage1_task_dir(stage1_root, t)
        if tdir is None:
            continue
        tmd = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8", errors="replace")
        clues = extract_task_clues(tmd)
        s_idx = load_cached_source_index_payload(
            tree_sha256=tree_by_tid.get(t, ""),
            workspace_dir=tdir / "workspace",
            cache_dir=source_index_cache_dir,
        )
        man = man_by_tid.get(t) or {}
        ver_add, _ = verify_candidate_additions(
            canonical_p0=[],
            valid_add=sorted(arm_pred_by_tid[t]),
            task_clues=clues,
            d_features_by_id=d_feats.get(t) or {},
            displayed_candidate_ids=list(man.get("displayed_candidate_ids") or []),
            rendered_repo_facts=list(man.get("rendered_repo_facts") or []),
            source_index=s_idx,
        )
        out[t] = set(ver_add)
    return out


def run_fv_applicability_and_loro_suite(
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
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    n_iter: int = 5000,
) -> dict[str, Any]:
    """Execute complete $0 offline FV applicability profiling + 7-Repo LORO routing evaluation."""
    audit_p = phase0_dir / "t11d-feature-audit.json"
    if audit_p.is_file():
        audit_obj = read_json(audit_p)
        if audit_obj.get("overall_status") != "PASS":
            raise RuntimeError(f"T11d feature audit status is not PASS: {audit_obj.get('overall_status')}")

    seals_by_tid = {
        str(obj["task_id"]): obj
        for ln in (stage1_root / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
        for obj in [json.loads(ln)]
    }
    raw_lbl = read_json(host_labels_path)
    lbl_map = raw_lbl.get("tasks") if isinstance(raw_lbl.get("tasks"), dict) else raw_lbl
    gold_by_tid = {
        str(k): set(v.get("gold_testcases") or [])
        for k, v in lbl_map.items()
        if isinstance(v, dict)
    }

    with (phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        feats_by_tid = {r["task_id"]: r for r in csv.DictReader(fh) if r["model"] == "deepseek-flash"}
    missing_feats = sorted(set(seals_by_tid) - set(feats_by_tid))
    if missing_feats:
        raise RuntimeError(f"Missing inference features for {len(missing_feats)} tasks: {missing_feats[:5]}")

    cues_by_tid: dict[str, dict[str, Any]] = {}
    for tid in seals_by_tid:
        tdir = _resolve_stage1_task_dir(stage1_root, tid)
        tmd = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8", errors="replace") if tdir else ""
        cues_by_tid[tid] = _extract_public_task_cues(tmd)

    def _split_ids(tids: list[str]) -> tuple[list[str], list[str], list[str]]:
        pos, pzg, neg = [], [], []
        for t in sorted(tids):
            ds = str(seals_by_tid[t].get("dataset") or "")
            g = gold_by_tid.get(t, set())
            if ds.startswith("train_pos") or t in ZERO_TARGET_POSITIVE_TASK_IDS:
                (pos if len(g) > 0 else pzg).append(t)
            else:
                neg.append(t)
        return pos, neg, pzg

    # Load Phase 3 (197 tasks)
    p3_rows = {
        str(o["task_id"]): o
        for ln in (phase3_root / "execution/factorial-runs-all197.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
        for o in [json.loads(ln)]
    }
    p3_pos, p3_neg, p3_pzg = _split_ids(list(p3_rows.keys()))
    p3_vrs_f0p = {t: _load_non_truncated_vrs([phase3_root, phase21_root], t, "F0_plus") for t in p3_rows}
    p3_vrs_f1p = {t: _load_non_truncated_vrs([phase3_root, phase21_root], t, "F1_plus") for t in p3_rows}
    p3_vmap_f0p = {t: aggregate_verdict_map_from_reports(v) for t, v in p3_vrs_f0p.items()}
    p3_vmap_f1p = {t: aggregate_verdict_map_from_reports(v) for t, v in p3_vrs_f1p.items()}
    p3_tier_f0p = {t: _v_tier_strict_from_reports(v) for t, v in p3_vrs_f0p.items()}
    p3_tier_f1p = {t: _v_tier_strict_from_reports(v) for t, v in p3_vrs_f1p.items()}

    # Load Phase 3.6 Pilot-32 (G1) & Phase 3.7 Train-149 (v2+G1)
    p35_rows = {
        str(o["task_id"]): (o, phase35_root)
        for ln in (phase35_root / "host-eval/derived-runs/G1/stage2-runs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
        for o in [json.loads(ln)]
    }
    p37_rows = {
        str(o["task_id"]): (o, phase37_root)
        for ln in (phase37_root / "execution/stage2-runs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
        for o in [json.loads(ln)]
    }
    pooled_rows: dict[str, tuple[dict[str, Any], Path]] = {**p35_rows, **p37_rows}
    p149_pos, p149_neg, p149_pzg = _split_ids(list(p37_rows.keys()))
    p181_pos, p181_neg, p181_pzg = _split_ids(list(pooled_rows.keys()))

    v532_vrs_b = {t: _load_non_truncated_vrs([rt], t, "B") for t, (_, rt) in pooled_rows.items()}
    v532_vrs_ctrl = {t: _load_non_truncated_vrs([rt], t, "F1_plus_v21_ctrl") for t, (_, rt) in pooled_rows.items()}
    v532_vmap_b = {t: aggregate_verdict_map_from_reports(v) for t, v in v532_vrs_b.items()}
    v532_vmap_ctrl = {t: aggregate_verdict_map_from_reports(v) for t, v in v532_vrs_ctrl.items()}
    v532_tier_b = {t: _v_tier_strict_from_reports(v) for t, v in v532_vrs_b.items()}
    v532_tier_ctrl = {t: _v_tier_strict_from_reports(v) for t, v in v532_vrs_ctrl.items()}

    # Offline `E_offline` prototype: run v2.2 modeler + verifier on A's saved validated_contract.json + A's valid_add/remove
    e_vmap_by_tid: dict[str, dict[str, str]] = {}
    e_add_filter_by_tid: dict[str, set[str]] = {}
    e_tasks_with_delta = 0
    e_tasks_verified_with_contract = 0
    e_v_tiers: Counter[str] = Counter()
    for t, (row, rt) in pooled_rows.items():
        ar_a = row["arms"]["A"]
        v_add = list(ar_a.get("valid_add") or [])
        v_rem = list(ar_a.get("valid_remove") or [])
        if not v_add and not v_rem:
            e_vmap_by_tid[t] = {}
            continue
        e_tasks_with_delta += 1
        vc = load_latest_validated_contract(rt / "execution/runs" / t / "A" / "scratch")
        tdir = _resolve_stage1_task_dir(stage1_root, t)
        if vc is None or tdir is None:
            e_vmap_by_tid[t] = {}
            continue
        e_tasks_verified_with_contract += 1
        cands = sorted(set(v_add) | set(v_rem))
        tm = model_tests_for_profile(repo_root=tdir / "workspace", raw_test_ids=cands, contract_doc=vc, parser_profile="v2.2")
        rep = run_machine_verification_for_profile(contract_doc=vc, test_models_doc=tm, parser_profile="v2.2")
        vm = aggregate_verdict_map_from_reports([rep])
        e_vmap_by_tid[t] = vm
        e_add_filter_by_tid[t] = set(v_add)
        e_v_tiers[_v_tier_strict_from_reports([rep])] += 1

    # Part I: Multi-dimensional Stratification
    strat_p3 = _stratify_cohort(
        pos_ids=p3_pos,
        seals_by_tid=seals_by_tid,
        gold_by_tid=gold_by_tid,
        feats_by_tid=feats_by_tid,
        cues_by_tid=cues_by_tid,
        arm_preds={
            a: {t: set(p3_rows[t]["arms"][a]["final_pred"]) for t in p3_pos}
            for a in ("F0", "F0_plus", "F1", "F1_plus")
        },
        v_tier_by_tid=p3_tier_f1p,
    )
    strat_p149 = _stratify_cohort(
        pos_ids=p149_pos,
        seals_by_tid=seals_by_tid,
        gold_by_tid=gold_by_tid,
        feats_by_tid=feats_by_tid,
        cues_by_tid=cues_by_tid,
        arm_preds={
            "CTRL": {t: set(p37_rows[t][0]["arms"]["F1_plus_v21_ctrl"]["final_pred"]) for t in p149_pos},
            "A": {t: set(p37_rows[t][0]["arms"]["A"]["final_pred"]) for t in p149_pos},
            "B": {t: set(p37_rows[t][0]["arms"]["B"]["final_pred"]) for t in p149_pos},
        },
        v_tier_by_tid=v532_tier_b,
    )
    strat_p181 = _stratify_cohort(
        pos_ids=p181_pos,
        seals_by_tid=seals_by_tid,
        gold_by_tid=gold_by_tid,
        feats_by_tid=feats_by_tid,
        cues_by_tid=cues_by_tid,
        arm_preds={
            "CTRL": {t: set(pooled_rows[t][0]["arms"]["F1_plus_v21_ctrl"]["final_pred"]) for t in p181_pos},
            "A": {t: set(pooled_rows[t][0]["arms"]["A"]["final_pred"]) for t in p181_pos},
            "B": {t: set(pooled_rows[t][0]["arms"]["B"]["final_pred"]) for t in p181_pos},
        },
        v_tier_by_tid=v532_tier_b,
    )

    # Part I.2: Method-level Verdict Reliability Matrix
    verdict_reliability = {
        "phase3_F0_plus_197": _compute_verdict_reliability_matrix(
            task_ids=list(p3_rows.keys()), seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, verdict_maps_by_tid=p3_vmap_f0p
        ),
        "phase3_F1_plus_197": _compute_verdict_reliability_matrix(
            task_ids=list(p3_rows.keys()), seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, verdict_maps_by_tid=p3_vmap_f1p
        ),
        "v532_CTRL_181": _compute_verdict_reliability_matrix(
            task_ids=list(pooled_rows.keys()), seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, verdict_maps_by_tid=v532_vmap_ctrl
        ),
        "v532_B_181": _compute_verdict_reliability_matrix(
            task_ids=list(pooled_rows.keys()), seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, verdict_maps_by_tid=v532_vmap_b
        ),
        "E_offline_v22_on_A_deltas_181": {
            "tasks_with_a_delta": e_tasks_with_delta,
            "tasks_verified_with_contract": e_tasks_verified_with_contract,
            "v_tier_counts": dict(sorted(e_v_tiers.items())),
            **_compute_verdict_reliability_matrix(
                task_ids=list(pooled_rows.keys()),
                seals_by_tid=seals_by_tid,
                gold_by_tid=gold_by_tid,
                verdict_maps_by_tid=e_vmap_by_tid,
                candidate_filter_by_tid=e_add_filter_by_tid,
            ),
        },
    }

    # Part I.3: Forensic Catalog of All FV-beats-Native PRs & strict-FV wins
    fv_win_catalog: list[dict[str, Any]] = []
    archetype_counts: Counter[str] = Counter()
    strict_fv_count = 0
    for t in p3_pos:
        p0 = set(seals_by_tid[t]["canonical_p0"])
        g = gold_by_tid[t]
        mn = compute_method_set_metrics(p0, g)
        arms_eval: dict[str, tuple[dict[str, Any], str]] = {
            "F0_plus": (compute_method_set_metrics(set(p3_rows[t]["arms"]["F0_plus"]["final_pred"]), g), p3_tier_f0p[t]),
            "F1_plus": (compute_method_set_metrics(set(p3_rows[t]["arms"]["F1_plus"]["final_pred"]), g), p3_tier_f1p[t]),
        }
        if t in pooled_rows:
            arms_eval["CTRL"] = (compute_method_set_metrics(set(pooled_rows[t][0]["arms"]["F1_plus_v21_ctrl"]["final_pred"]), g), v532_tier_ctrl[t])
            arms_eval["B"] = (compute_method_set_metrics(set(pooled_rows[t][0]["arms"]["B"]["final_pred"]), g), v532_tier_b[t])
        winners = [(nm, m, vt) for nm, (m, vt) in arms_eval.items() if m["f1"] > mn["f1"] + 1e-9]
        if not winners:
            continue
        winners.sort(key=lambda x: (-x[1]["f1"], x[0]))
        best_nm, best_m, best_vt = winners[0]
        f0_f1 = compute_method_set_metrics(set(p3_rows[t]["arms"]["F0"]["final_pred"]), g)["f1"]
        f1_f1 = compute_method_set_metrics(set(p3_rows[t]["arms"]["F1"]["final_pred"]), g)["f1"]
        a_f1 = compute_method_set_metrics(set(pooled_rows[t][0]["arms"]["A"]["final_pred"]), g)["f1"] if t in pooled_rows else -1.0
        is_strict = (
            (arms_eval["F0_plus"][0]["f1"] > max(mn["f1"], f0_f1) + 1e-9)
            or (arms_eval["F1_plus"][0]["f1"] > max(mn["f1"], f1_f1) + 1e-9)
            or (t in pooled_rows and arms_eval["B"][0]["f1"] > max(mn["f1"], a_f1) + 1e-9)
        )
        if is_strict:
            strict_fv_count += 1
        d_tp = best_m["tp"] - mn["tp"]
        d_fp = best_m["fp"] - mn["fp"]
        shift_kind = "ADD_TP_ONLY" if (d_tp > 0 and d_fp >= 0) else ("PRUNE_FP_ONLY" if (d_tp == 0 and d_fp < 0) else "ADD_TP_AND_PRUNE_FP")
        if any(vt in {"V2", "V3", "V4"} for _, _, vt in winners):
            arch = "M1_CONFLICT_WITNESS_DISCOVERY_OR_PRUNING"
        elif any(vt == "V1" for _, _, vt in winners):
            arch = "M2_SCOPE_DISJOINT_SIBLING_PRUNING"
        else:
            arch = "M3_CONTRACT_STRUCTURED_SEARCH_RECOVERY"
        archetype_counts[arch] += 1
        fv_win_catalog.append({
            "task_id": t,
            "repo": _repo_of(t),
            "title": cues_by_tid[t]["title"],
            "p0_len": len(p0),
            "gold_len": len(g),
            "native_f1": round(mn["f1"], 4),
            "best_fv_arm": best_nm,
            "best_fv_f1": round(best_m["f1"], 4),
            "best_fv_tier": best_vt,
            "delta_f1_pp": round(100.0 * (best_m["f1"] - mn["f1"]), 2),
            "shift_kind": shift_kind,
            "strict_fv_win": is_strict,
            "archetype": arch,
            "native_strata": classify_native_p0_failure_strata(p0_set=p0, gold_set=g, is_negative_partition=False, task_id=t),
            "winning_arms": [{"arm": nm, "f1": round(m["f1"], 4), "v_tier": vt} for nm, m, vt in winners],
        })

    # Part II: Strict 7-Repo LORO On-Demand Triggered FV Routing
    def _pred_map_p3(arm: str) -> dict[str, set[str]]:
        return {t: set(p3_rows[t]["arms"][arm]["final_pred"]) for t in p3_rows}

    def _cost_map_p3(arm: str) -> dict[str, float | None]:
        return {t: _cost_from_usage(p3_rows[t]["arms"][arm].get("usage")) for t in p3_rows}

    def _pred_map_v532(arm: str) -> dict[str, set[str]]:
        return {t: set(row["arms"][arm]["final_pred"]) for t, (row, _) in pooled_rows.items()}

    def _cost_map_v532(arm: str) -> dict[str, float | None]:
        return {t: _cost_from_usage(row["arms"][arm].get("usage")) for t, (row, _) in pooled_rows.items()}

    p3_f1p_preds = _pred_map_p3("F1_plus")
    v532_ctrl_preds = _pred_map_v532("F1_plus_v21_ctrl")
    v532_b_preds = _pred_map_v532("B")
    v532_a_preds = _pred_map_v532("A")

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
    loro_evals = {
        "train149_phase37": {
            "CTRL": run_loro_evaluation_for_arm(
                arm_label="train149_CTRL", pos_ids=p149_pos, neg_ids=p149_neg, pzg_ids=p149_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=v532_ctrl_preds, vmap_by_tid=v532_vmap_ctrl,
                cost_by_tid=_cost_map_v532("F1_plus_v21_ctrl"), t12c_by_tid=t12c_ctrl,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
            "B": run_loro_evaluation_for_arm(
                arm_label="train149_B", pos_ids=p149_pos, neg_ids=p149_neg, pzg_ids=p149_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=v532_b_preds, vmap_by_tid=v532_vmap_b,
                cost_by_tid=_cost_map_v532("B"), t12c_by_tid=t12c_b,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
            "E_offline_A_plus_v22": run_loro_evaluation_for_arm(
                arm_label="train149_E_offline", pos_ids=p149_pos, neg_ids=p149_neg, pzg_ids=p149_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=v532_a_preds, vmap_by_tid=e_vmap_by_tid,
                cost_by_tid=_cost_map_v532("A"), t12c_by_tid=t12c_a,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
        },
        "pooled181_v532": {
            "CTRL": run_loro_evaluation_for_arm(
                arm_label="pooled181_CTRL", pos_ids=p181_pos, neg_ids=p181_neg, pzg_ids=p181_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=v532_ctrl_preds, vmap_by_tid=v532_vmap_ctrl,
                cost_by_tid=_cost_map_v532("F1_plus_v21_ctrl"), t12c_by_tid=t12c_ctrl,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
            "B": run_loro_evaluation_for_arm(
                arm_label="pooled181_B", pos_ids=p181_pos, neg_ids=p181_neg, pzg_ids=p181_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=v532_b_preds, vmap_by_tid=v532_vmap_b,
                cost_by_tid=_cost_map_v532("B"), t12c_by_tid=t12c_b,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
            "E_offline_A_plus_v22": run_loro_evaluation_for_arm(
                arm_label="pooled181_E_offline", pos_ids=p181_pos, neg_ids=p181_neg, pzg_ids=p181_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=v532_a_preds, vmap_by_tid=e_vmap_by_tid,
                cost_by_tid=_cost_map_v532("A"), t12c_by_tid=t12c_a,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
        },
        "train197_phase3": {
            "F1_plus": run_loro_evaluation_for_arm(
                arm_label="train197_F1_plus", pos_ids=p3_pos, neg_ids=p3_neg, pzg_ids=p3_pzg,
                seals_by_tid=seals_by_tid, gold_by_tid=gold_by_tid, feats_by_tid=feats_by_tid,
                cues_by_tid=cues_by_tid, arm_pred_by_tid=p3_f1p_preds, vmap_by_tid=p3_vmap_f1p,
                cost_by_tid=_cost_map_p3("F1_plus"), t12c_by_tid=t12c_f1p,
                outer_repos=outer_repos, n_iter=n_iter,
            ),
        },
    }

    report = {
        "schema": "v532-fv-applicability-and-loro-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "api_cost_usd": 0.0,
        "cohorts": {
            "train197_phase3": {"n_pos": len(p3_pos), "n_neg": len(p3_neg), "n_pos_zero_gold": len(p3_pzg)},
            "train149_phase37": {"n_pos": len(p149_pos), "n_neg": len(p149_neg), "n_pos_zero_gold": len(p149_pzg)},
            "pooled181_v532": {"n_pos": len(p181_pos), "n_neg": len(p181_neg), "n_pos_zero_gold": len(p181_pzg)},
        },
        "stratification": {
            "train197_phase3": strat_p3,
            "train149_phase37": strat_p149,
            "pooled181_v532": strat_p181,
        },
        "verdict_reliability_matrix": verdict_reliability,
        "fv_win_catalog_summary": {
            "total_pos_prs_where_fv_beats_native": len(fv_win_catalog),
            "strict_fv_wins_gt_native_and_spec": strict_fv_count,
            "archetype_counts": dict(sorted(archetype_counts.items())),
        },
        "fv_win_catalog": fv_win_catalog,
        "loro_on_demand_routing": loro_evals,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    out_file = output_dir / "fv-applicability-and-loro-report.json"
    write_json(out_file, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--n-iter", type=int, default=5000)
    args = parser.parse_args()
    rep = run_fv_applicability_and_loro_suite(output_dir=args.output_dir, n_iter=args.n_iter)
    print(json.dumps({
        "output_json": str(args.output_dir / "fv-applicability-and-loro-report.json"),
        "live_model_calls_made": rep["live_model_calls_made"],
        "cohorts": rep["cohorts"],
        "fv_win_catalog_summary": rep["fv_win_catalog_summary"],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
